---
name: upgrade-service
description: >-
  End-to-end best-practices workflow for safely upgrading services, container
  images, Helm charts, custom forks, and cluster addons in chat.publicai.co
  (Open WebUI, LiteLLM, Lago, ClickStack, Chatwoot, Listmonk, Argo CD,
  Prometheus/Grafana/Loki, AWS Load Balancer Controller, etc.). Use whenever
  asked to upgrade, bump, update, or patch an upstream service or dependency,
  assess version changelogs and database migrations, verify an upgrade on
  staging, and open a production PR to main.
---

# Skill: Safely Upgrading Services & Dependencies

Use this runbook whenever upgrading any service, container image, Helm chart, custom fork, or cluster addon in `chat.publicai.co`. Never treat a version bump as a blind tag swap—always audit every intermediate release, check database migrations and prerequisites, validate on staging (`dev`), and promote cleanly to production via a Pull Request to `main`.

> **Component-specific checklists & templates:** Read [`./references/component-playbooks.md`](./references/component-playbooks.md) for the specific service you are upgrading (Open WebUI, LiteLLM, Lago, ClickStack, Chatwoot, Listmonk, Argo CD, or upstream Helm charts) and for the Upgrade Brief and PR templates.

---

## Component Inventory & Deployment Patterns

Every managed workload in this repo falls into one of four patterns:

| Pattern | Services | Where Version Is Pinned | Migration / State Risk |
| :--- | :--- | :--- | :--- |
| **A. In-repo Helm chart + upstream image** | Open WebUI, SearXNG, Tika, Listmonk, Chatwoot, Cloudflared | `argo/environments/{staging,prod}/*-values.yaml`, chart `values.yaml`, `Chart.yaml` `appVersion`, helper Job fallbacks | Open WebUI (Alembic `openwebui-db-migrations` pre-Deployment Sync Job by default, or `db-migrations` initContainer + `Recreate` for schema-breaking upgrades + `config-syncer`), Listmonk (`--upgrade` initContainer), Chatwoot (Rails `db-migrate` Job) |
| **B. Custom Public AI fork (`forpublicai/*`) + in-repo chart** | LiteLLM (`litellm-v2`), Lago (`lago-api` + `lago-front` + workers) | Fork repo (`1_publicai_sync_and_build.yml`) → `pai-v<upstream>-b<N>` in `platform-values.yaml`, `charts/platform/values.yaml`, `lago/Chart.yaml`, `lago-business-exporter` | LiteLLM (`litellm-migration` Prisma initContainer + custom Python glue), Lago (`migrate-db` Rails Sync Job + `lago-catalog-syncer` + Zuplo contract) |
| **C. External Helm chart in Argo CD or `Chart.yaml`** | ClickStack & Operators, Prometheus, Grafana, Loki, Promtail, AWS LB Controller, Metrics Server | `argo/apps/{staging,production}/*.yaml` (`targetRevision`), or `charts/*/Chart.yaml` + `Chart.lock` | CRDs (`ServerSideApply=true`, operator-before-workload wave ordering), ClickHouse/Loki/Prometheus PVCs & retention |
| **D. Terraform-managed addon / infra** | Argo CD, EKS, Aurora PostgreSQL, ElastiCache Redis, ESO | `terraform/*.tf` (staging), `terraform_publicai/*.tf` (prod) | **Terraform PR-only** — never run `terraform apply` locally; watch for pre-upgrade resource conflicts |

---

## Non-Negotiable Safety Rules

1. **Never push directly to `main`, and never force-push any branch.** Production changes always go through a Ready-for-Review Pull Request to `main`.
2. **Audit every intermediate version** between `current` and `target`—never read only the latest release notes.
3. **Never run `terraform apply` or `terraform destroy` locally.** For Terraform changes, validate with `terraform fmt -check` and `terraform validate` and let GitHub Actions apply via PR.
4. **AWS Secrets Manager before GitOps.** If an upgrade requires new secrets/env vars fetched by External Secrets Operator (ESO), add them to AWS Secrets Manager (`us-east-1` staging, `eu-central-2` prod) **before** deploying, or ESO will fail with `SecretSyncedError`.
5. **Keep staging and production sizing separate.** Staging (`argo/environments/staging/`) uses lean sizing; production (`argo/environments/prod/`) uses historical peak sizing. Never copy staging resource requests/limits into production or vice versa.
6. **Protect the shared Aurora PostgreSQL 16 cluster.** Open WebUI, LiteLLM, Lago, Listmonk, and Chatwoot share Aurora Serverless v2 clusters (`staging-aichat-db` in `us-east-1`, `publicai-database-1` in `eu-central-2`). Heavy migrations or long locks can impact sibling services; take a manual cluster snapshot before risky or irreversible production migrations.

---

## 8-Phase Upgrade Workflow

### Phase 1: Inventory Current State & Exact Version Span

Before researching upstream, establish the exact baseline in the repository:

1. **Find every version pin** for the target component (do not miss secondary pins!):
   - `argo/environments/staging/<app>-values.yaml` and `argo/environments/prod/<app>-values.yaml`
   - `charts/<app>/values.yaml` and subchart `values.yaml`
   - `charts/<app>/Chart.yaml` (`appVersion`, `version`, `dependencies`) and `Chart.lock`
   - Helper Jobs / sidecars / exporters referencing the same image (e.g., `charts/chat/templates/config-syncer.yaml` fallback tag, `lago-business-exporter` using `litellm-v2`, `lago.version` driving `lago-front` and `lago-events-processor`)
   - `argo/apps/{staging,production}/<app>.yaml` (`targetRevision`)
   - `terraform/` and `terraform_publicai/` if Terraform-managed
2. **Check staging vs. prod drift & open PRs:**
   ```bash
   gh pr list --state open --base main --json number,title,headRefName,files
   git log -n 10 --oneline -- argo/environments/prod/<app>-values.yaml argo/environments/staging/<app>-values.yaml charts/<app>/
   ```
   - If another open PR already edits the same values file, coordinate so you do not silently revert or conflict with it.
   - Check recent commits and inline comments in `*-values.yaml` for existing **upgrade notes** (e.g., `platform-values.yaml` documents LiteLLM `RouteChecks` compatibility notes).
3. **For custom forks (`litellm-v2`, `lago-api`):** Record both the upstream semver embedded in the tag (e.g., `v1.108.35` in `pai-v1.108.35-b27`) and the Public AI custom patches carried in the fork.

---

### Phase 2: Exhaustive Upstream Changelog, Release & Diff Audit

Fetch the official upstream source (GitHub Releases, `CHANGELOG.md`, official upgrade guides, Helm chart changelog, and GitHub Security Advisories / GHSAs) and inspect **every single release between `current_version` and `target_version`**.

> **Multi-hop check:** If jumping multiple minor or major versions, verify whether upstream requires stepping through intermediate versions (common for DB schema squash migrations, ClickHouse/Postgres upgrades, or major chart rewrites). If so, plan explicit sequential hops rather than a single jump.

Check every release against this **9-Point Breaking-Change Audit**:

1. **Database & Schema Migrations**
   - Inspect upstream migration files (e.g., `migrations/` for Alembic/Prisma, `db/migrate/` for Rails) added between `current` and `target`.
   - Flag: table rewrites, `ALTER TABLE ... ADD COLUMN ... NOT NULL` without defaults, index builds without `CONCURRENTLY`, column drops/renames, long backfills, or raised minimum PostgreSQL/Redis/ClickHouse versions.
   - Check whether migrations run automatically via Argo Sync hook Job (`openwebui-db-migrations` default, `lago` `migrate-db`, `chatwoot` `db-migrate`) or initContainer (`litellm-migration`, `listmonk --upgrade`, or `open-webui` `db-migrations` when using the `Recreate` breaking/long-lock escape hatch).
   - **Backward-compatibility & lock-safety gate (required before using Sync Job mode):** Because pre-Deployment Sync Jobs (`sync-wave: "-2"` / `"-1"`) execute *before* Wave 0 updates the Deployment, old pods continue serving traffic while the migration runs. You **must** audit every intermediate upstream migration to confirm **both** (a) old pods remain schema-compatible with every change and (b) no migration introduces **long-held DDL locks or large blocking backfills in the same run** (e.g., `CREATE INDEX` without `CONCURRENTLY` on large tables, table rewrites, `ADD COLUMN` followed by a multi-minute table scan inside one revision before `autocommit_block()` — as in Open WebUI v0.14.3's `5e7a2c9d4b13`, which held `ACCESS EXCLUSIVE` on `chat_message` ~5 min — or multi-minute row-locking backfills on hot tables like `chat`/`note`/`message`). Neither per-revision stepping nor `lock_timeout=10s` (which only bounds waiting to *acquire* a lock, not *hold* duration) prevents intra-revision locks; even "additive" migrations can silently stall live traffic while `/ready` stays green.
   - Verify timeouts & resources: will the migration finish within `activeDeadlineSeconds` (Job mode), `progressDeadlineSeconds` + `lockWaitTimeoutSeconds` (`Recreate` + initContainer mode), probe `initialDelaySeconds`, or container memory limits?
2. **Pre-Upgrade Prerequisites & Ordering**
   - Must anything happen **before** bumping the image/chart? Examples:
     - Adding new keys to AWS Secrets Manager (ESO)
     - Upgrading an operator/CRD chart first (e.g., `clickstack-operators` before `clickstack`)
     - Pruning or renaming an existing Kubernetes resource that the new chart will adopt/conflict with (e.g., pruning a custom `Service/argocd-application-controller` before upgrading `argo-cd >= 10.13.0`)
     - Running a one-time data backfill or pausing a CronJob/worker queue
3. **Helm Chart & Kubernetes Manifest Changes**
   - For external Helm charts (`clickstack`, `prometheus`, `grafana`, `loki`, `aws-load-balancer-controller`, `argo-cd`) or vendored charts (`lago`): diff upstream `values.yaml` and templates between `current` and `target`.
   - Check for renamed/removed value keys, CRD updates (does Argo CD need `ServerSideApply=true` or manual CRD apply?), deprecated Kubernetes APIs, changed `securityContext` UID/GID (can break existing PVC file ownership!), or changed ports/health probe paths.
4. **Environment Variables, Config Schema & Default Flips**
   - Identify removed, renamed, or newly required env vars/config keys.
   - Watch for **newly enabled default features** that alter behavior, cost, telemetry volume, or attack surface (e.g., high-cardinality OTel metrics, new webhook endpoints, changed serialization codecs, changed CORS/XFF proxy handling).
5. **Custom Glue, Syncers & Cross-Service Contracts**
   - Verify every repo-owned integration against upstream changes (see [`./references/component-playbooks.md`](./references/component-playbooks.md)):
     - Open WebUI: `charts/chat/scripts/sync-openwebui-config.py` (`config`, `model`, `access_grant`, `"user"` tables + Redis cache prefix) and `charts/chat/models.yaml`
     - LiteLLM: `custom_auth.py`, `custom_lago_callback.py`, `custom_error_messages.py`, `custom_model_mode_guard.py`, `lago-business-exporter`
     - Lago: `charts/platform/lago-catalog.yaml`, `lago-catalog-syncer`, and Zuplo billing handlers (`platform.publicai.co`)
     - Observability: Prometheus & ClickStack scrape jobs, metric names, and Grafana/ClickStack dashboards
6. **Companion & Dependency Compatibility**
   - Check version coupling across paired containers/services (`lago-api` ↔ `lago-front` ↔ `lago-events-processor`, `open-webui` ↔ `tika`/`searxng`, `clickstack-operators` ↔ `clickstack`).
7. **Zero-Downtime Rolling Update vs. Schema-Breaking / Heavy-Migration Rollout Pattern**
   - **Backward-compatible & lock-safe migrations (default):** During `RollingUpdate` (`maxUnavailable: 0, maxSurge: 1`) paired with a pre-Deployment Sync hook Job (`openwebui-db-migrations`, `sync-wave: "-2"`), old pods (`N`) keep serving traffic while the migration Job steps one Alembic revision per transaction (a modest bound on cross-revision lock hold windows; trade-off: removes all-or-nothing chain commits, so a `55P03` lock timeout at revision N leaves revisions `1..N-1` committed while old pods serve) with `PGOPTIONS="-c lock_timeout=10s"` (bounds waiting to *acquire* a lock only, not intra-revision hold time) until new pods (`N+1`) become Ready. Only rely on this mode after confirming in Phase 2 that every intermediate migration is both schema-compatible with currently serving old pods and free of long-held DDL locks or large blocking backfills on hot tables ("additive" alone is not sufficient).
   - **Schema-breaking, long-lock, or large-backfill migrations:** If a migration drops/renames columns, hashes credentials in place, rewrites stored data formats incompatibly with old pods, or takes long-held DDL locks / large blocking backfills in the same run (e.g., non-concurrent `CREATE INDEX` or full-table row-locking backfills on multi-GB tables), **do NOT use `RollingUpdate` and do NOT leave `migrations.job.enabled: true`** (the Sync Job executes at wave `-2` *before* `Recreate` stops old pods — Helm enforces a template `fail` if `strategy.type: Recreate` is combined with `migrations.job.enabled: true`). Instead, use the **2-step Recreate → Restore escape hatch**:
     1. **Check live production table sizes before deploying** (read-only `pg_stat_user_tables` / `pg_total_relation_size`) so you do not extrapolate a 5-second staging migration to a multi-GB production table. Also check Postgres `statement_timeout` and `lock_timeout`.
     2. **Upgrade PR:** Set `migrations.job.enabled: false`, `migrations.initContainer.enabled: true`, `strategy.type: Recreate` (terminates old pods before the lock-bounded, per-revision `db-migrations` initContainer runs with `ENABLE_DB_MIGRATIONS=false` on the main container and `PYTHONUNBUFFERED=1`), raise `progressDeadlineSeconds` (e.g., `7200` for multi-GB prod backfills), **and either raise `migrations.lockWaitTimeoutSeconds` to at least the expected migration duration (e.g., `7200`) or temporarily run 1 replica** (when `autoscaling.enabled: true`, set **both** `autoscaling.minReplicas: 1` **and** `autoscaling.maxReplicas: 1`, or temporarily disable autoscaling with `app.replicas: 1` — setting `minReplicas: 1` alone does not prevent the HPA from keeping `>= 2` replicas) so sibling replicas waiting on the advisory lock do not repeatedly time out every 300s, crash-loop with backoff, and fire `helper_job_last_run_status=0` alerts in ClickStack. Take a manual Aurora snapshot before merging.
     3. **Post-upgrade restore PR (mandatory):** Once the upgrade is `Synced` + `Healthy` and verified in production, immediately open a follow-up PR reverting to `migrations.job.enabled: true`, `migrations.initContainer.enabled: false`, `strategy.type: RollingUpdate` (`maxUnavailable: 0, maxSurge: 1`), `progressDeadlineSeconds: 600`, `migrations.lockWaitTimeoutSeconds: 300`, and steady-state replica/HPA bounds (`minReplicas: 2`, `maxReplicas: 5` in prod).
8. **Security, CVEs & Hardening**
   - Note any CVEs/GHSAs resolved by the upgrade.
   - Audit new endpoints, webhook receivers, default auth settings, and metrics exposure against our ingress (`charts/ingress/`) and egress NetworkPolicies.
9. **Rollback Feasibility (Reversible vs. Irreversible)**
   - **Reversible:** Stateless or additive-only schema changes → reverting the image/chart tag in Git restores service cleanly.
   - **Irreversible:** Destructive DB migrations, data format rewrites, or CRD storage version changes → rollback requires an Aurora RDS snapshot restore (or explicit down-migration). State this clearly upfront!

#### Deliverable Before Editing: Write an Upgrade Risk & Action Brief
Summarize your findings using the template in [`./references/component-playbooks.md`](./references/component-playbooks.md) before making edits. If the upgrade is **High Risk** (irreversible DB migration, maintenance window needed, or major chart rewrite), pause and confirm the plan with the maintainer before deploying.

---

### Phase 3: Execute Pre-Upgrade Prerequisites

Complete every prerequisite **before** pushing the version bump:

1. **AWS Secrets Manager (if new keys are required):**
   - Add keys to staging (`us-east-1`) first, and to prod (`eu-central-2`) before merging the prod PR.
2. **Database Backup / Snapshot (mandatory for DB migrations or major upgrades):**
   - Before production deployment (and before risky staging upgrades if staging state matters), create a manual Aurora cluster snapshot and wait for it to become `available`:
     ```bash
     # Production (eu-central-2)
     aws rds create-db-cluster-snapshot \
       --region eu-central-2 \
       --db-cluster-identifier publicai-database-1 \
       --db-cluster-snapshot-identifier "pre-upgrade-<service>-<target>-$(date -u +%Y%m%d-%H%M)"

     aws rds wait db-cluster-snapshot-available \
       --region eu-central-2 \
       --db-cluster-snapshot-identifier "pre-upgrade-<service>-<target>-..."
     ```
     *(Use `aws rds describe-db-cluster-snapshots --region eu-central-2 --db-cluster-snapshot-identifier <id>` to confirm `Status: available`.)*
3. **Custom Fork Sync & Build (for `litellm-v2` or `lago-api`):**
   - Sync/merge upstream into the Public AI fork repo, resolve conflicts with custom patches, run fork tests, merge the fork PR, trigger `.github/workflows/1_publicai_sync_and_build.yml` via `gh workflow run`, and confirm the new immutable `pai-v<upstream>-b<N>` image is published to GHCR before updating `chat.publicai.co`.
4. **Ordered Pre-Upgrade GitOps PRs:**
   - If a prerequisite must land first (e.g., upgrading `clickstack-operators`, pruning a conflicting Kubernetes `Service`, or updating scrape targets), deploy and verify that step first until Argo CD is `Synced` + `Healthy`.

---

### Phase 4: Apply Changes & Run Local Pre-Flight Validation

1. **Edit staging values and shared chart templates cleanly:**
   - Update all relevant version pins for staging (and shared chart templates/defaults/tests if applicable).
   - If updating external Helm chart dependencies in `charts/*/Chart.yaml`, run `helm dependency update <chart-dir>` so `Chart.lock` and packaged subcharts stay in sync.
   - If adding a new security or config guardrail (e.g., disabling a risky default feature), add a unit test under `charts/<chart>/tests/` following the existing test patterns.
2. **Validate Helm rendering (both staging and prod overlays):**
   ```bash
   helm lint charts/<chart>
   helm template <release> charts/<chart> \
     -f charts/<chart>/values.yaml \
     -f argo/environments/staging/<app>-values.yaml > /tmp/rendered-staging.yaml
   helm template <release> charts/<chart> \
     -f charts/<chart>/values.yaml \
     -f argo/environments/prod/<app>-values.yaml > /tmp/rendered-prod.yaml
   ```
   - Diff rendered manifests against `origin/main` (e.g., via `git stash` / worktree or `helm template`) to confirm **only intended resources change**—no accidental Secret deletions, selector immutability errors, or unintended resource-limit changes!
3. **Run repository automated tests & validators:**
   ```bash
   # Platform / Chat / LiteLLM / Lago model & secret integrity
   python3 health-check/model-code-check.py

   # Chart unit tests (run all relevant suites)
   python3 -m unittest discover -s charts/platform/charts/litellm/tests -v
   python3 -m unittest discover -s charts/chat/tests -v
   python3 -m unittest discover -s charts/ingress/tests -v
   python3 -m unittest discover -s charts/monitoring-resources/tests -v
   ```
4. **If Terraform files were touched:**
   ```bash
   terraform -chdir=terraform fmt -check && terraform -chdir=terraform validate
   terraform -chdir=terraform_publicai fmt -check && terraform -chdir=terraform_publicai validate
   ```

---

### Phase 5: Deploy to Staging (`dev`) & Monitor Rollout

Staging Argo CD tracks the **`dev`** branch on `staging-main-cluster` (`us-east-1`).

1. **Apply the staging changes to `dev` and push** (never force-push).
2. **Connect to staging EKS and watch the rollout closely:**
   ```bash
   aws eks update-kubeconfig --region us-east-1 --name staging-main-cluster
   ```
   - Check Argo CD application status (`Synced` and `Healthy`, no stuck Sync/PostSync hooks).
   - Watch pods, migration Jobs, initContainers, and Kubernetes events in real time:
     ```bash
     kubectl get pods,jobs -n <namespace> -w
     kubectl get events -n <namespace> --sort-by='.lastTimestamp' | tail -n 30
     ```
   - **Inspect migration & hook Job logs explicitly** (e.g., `openwebui-db-migrations`, `litellm-migration` initContainer, `platform-migrate-db`, `chat-config-syncer`, `lago-catalog-syncer`, `chatwoot-db-migrate`). Record **migration duration** (and verify OTel traces/metrics in ClickStack) and any warnings—this predicts production migration behavior.
   - Confirm ExternalSecrets remain `SecretSynced`:
     ```bash
     kubectl get externalsecret -n <namespace>
     ```
   - **Rollout restart if config-cached:** For LiteLLM (or any service that loads ConfigMaps/Secrets only at boot), if the pod template hash did not trigger a restart:
     ```bash
     kubectl rollout restart deployment/litellm -n platform
     kubectl rollout status deployment/litellm -n platform
     ```

---

### Phase 6: Staging Verification & Smoke-Test Checklist

Do **not** open a production PR until every applicable check passes on staging:

- [ ] **Argo CD:** Target app (and dependent apps) are `Synced` and `Healthy` with zero unexpected diffs.
- [ ] **Pods & Jobs:** All pods `Running` and `Ready`, `0` unexpected restarts/OOMKills, all migration and PostSync Jobs `Completed`.
- [ ] **Pod Logs & ClickStack:** No new crash loops, tracebacks, schema errors, auth failures, OTel/gRPC `RESOURCE_EXHAUSTED` errors, or sudden memory/cardinality spikes.
- [ ] **Automated Health Checks:**
  - `python3 health-check/litellm.py --staging` (for LiteLLM / platform / Lago upgrades)
  - `python3 health-check/platform_e2e.py` (when targeting staging)
- [ ] **Component Functional E2E Smoke Tests:** Run the specific functional checks listed in [`./references/component-playbooks.md`](./references/component-playbooks.md) (e.g., staging Chat UI login + streaming completion + file upload/RAG for Open WebUI; `/v1/models` + completion + Lago event ingestion for LiteLLM/Lago; dashboard/query + ingestion for ClickStack).
- [ ] **Soak Check (Major / DB-Migrating Upgrades):** Wait at least 15–30 minutes (or longer for stateful/high-traffic components) and re-check pod RSS memory stability, background workers, and scheduled CronJobs before promoting to prod.

If staging fails: investigate logs/events, fix forward on `dev` or revert the staging commit, and do **not** promote to `main` until staging is completely green.

---

### Phase 7: Open Production Pull Request to `main`

1. **Re-check for conflicting open PRs:**
   ```bash
   gh pr list --state open --base main --json number,title,headRefName,files
   ```
2. **Branch cleanly off `origin/main`** (e.g., `chore/upgrade-<service>-<version>`):
   - **Important:** Do NOT blindly open a PR from `dev` into `main` if `dev` contains unrelated or staging-only changes! Create a clean branch from `origin/main` containing only the verified upgrade changes (shared chart/template changes + `argo/environments/prod/*-values.yaml` + any matching staging values updates so `main` stays consistent).
   - Double-check that **production resource requests/limits, replica counts, domains, AWS regions (`eu-central-2`), S3 buckets, and secret paths** were not accidentally overwritten with staging values.
3. **Re-run all Phase 4 local validations** (`helm lint`, `helm template` with prod values, unit tests, `model-code-check.py`, `terraform fmt/validate` if applicable).
4. **Push branch and open a Ready-for-Review PR targeting `main`** using the PR template in [`./references/component-playbooks.md`](./references/component-playbooks.md). Every upgrade PR **must** include:
   - Exact version diff (`from` → `to`) + links to upstream releases/changelogs
   - Summary of all intermediate breaking changes, deprecations, and CVEs
   - Database migrations & pre-merge prerequisites (e.g., prod AWS Secrets Manager keys, prod Aurora snapshot command)
   - Helm / values / custom glue changes
   - Timestamped staging verification evidence (Argo CD status, migration duration/logs, smoke test results)
   - Clear **Rollback Plan** (reversible Git revert vs. Aurora snapshot restore)

---

### Phase 8: Post-Merge Production Rollout & Verification

1. **Pre-merge gate:** Confirm all prod prerequisites are done (prod AWS Secrets Manager keys in `eu-central-2`, manual Aurora snapshot `available` if DB migration is risky/irreversible, any prerequisite PR already synced).
2. **After merge to `main`**, switch to production EKS (`eu-central-2`, `prod-main-cluster`) and monitor rollout:
   ```bash
   aws eks update-kubeconfig --region eu-central-2 --name prod-main-cluster
   kubectl get pods,jobs -n <namespace> -w
   kubectl get events -n <namespace> --sort-by='.lastTimestamp' | tail -n 30
   ```
3. **Verify production health:**
   - Argo CD app reaches `Synced` + `Healthy`
   - Migration / PostSync Jobs succeed cleanly
   - Run `python3 health-check/litellm.py` (for platform/LiteLLM) and verify live endpoints (`https://chat.publicai.co`, `https://status.publicai.co`, etc.)
   - Check ClickStack logs/metrics/traces for error-rate spikes or memory anomalies over the next 15–30 minutes
4. **Post-upgrade steady-state cleanup & branch hygiene:**
   - If the breaking/long-lock upgrade escape hatch (`migrations.job.enabled: false`, `migrations.initContainer.enabled: true`, `strategy.type: Recreate`, elevated `progressDeadlineSeconds`, elevated `lockWaitTimeoutSeconds` or 1 replica) was used, open a follow-up PR immediately after verifying production to restore `migrations.job.enabled: true`, `migrations.initContainer.enabled: false`, `strategy.type: RollingUpdate` (`maxUnavailable: 0, maxSurge: 1`), `progressDeadlineSeconds: 600`, `migrations.lockWaitTimeoutSeconds: 300`, and steady-state replicas.
   - Sync `dev` with `main` if any last-minute adjustment or restore PR was merged so staging does not drift behind production.
