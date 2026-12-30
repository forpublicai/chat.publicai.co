# Component Upgrade Playbooks & Templates

Detailed per-service checklists, version-pin locations, known gotchas, and ready-to-use templates for `chat.publicai.co`. Read the section matching the component you are upgrading.

---

## 1. Open WebUI (`charts/chat/charts/open-webui`)

- **Upstream source:** `https://github.com/open-webui/open-webui/releases`
- **Image:** `ghcr.io/open-webui/open-webui:<tag>`
- **Version pins to check & update:**
  1. `argo/environments/staging/chat-values.yaml` (`open-webui.app.image.tag`)
  2. `argo/environments/prod/chat-values.yaml` (`open-webui.app.image.tag`)
  3. `charts/chat/charts/open-webui/values.yaml` (default `app.image.tag`)
  4. `charts/chat/charts/open-webui/Chart.yaml` (`appVersion`)
  5. `charts/chat/templates/config-syncer.yaml` (fallback image tag in the `else` branch)
- **Database & migrations:**
  - Runs **Alembic migrations** via `/migrations/run-db-migrations.py` against the `openwebui` DB in Aurora PostgreSQL 16 (with `ENABLE_DB_MIGRATIONS=false` on the main app container so app pods never race on Alembic DDL/backfills).
  - **Per-revision stepping & DDL `lock_timeout` (scope & trade-offs):** Upstream `backend/open_webui/migrations/env.py` (lines 108–109) calls `alembic.context.begin_transaction()` without `transaction_per_migration=True`, wrapping a multi-revision `command.upgrade()` in one outer transaction until the chain finishes (or until a revision enters `op.get_context().autocommit_block()`, which commits the outer transaction before its internal batches). As a modest bound on cross-revision lock hold windows, `run-db-migrations.py` steps through `ScriptDirectory` **one revision per transaction** and sets `PGOPTIONS="-c lock_timeout=10s"` (`migrations.ddlLockTimeout`, default `"10s"`) so DDL fails fast instead of waiting indefinitely behind live app queries and queuing subsequent traffic. **Explicit limits:** (1) `lock_timeout` only bounds waiting to *acquire* a lock — neither it nor per-revision stepping prevents a long lock held *inside* a single revision (for example, v0.14.3's `5e7a2c9d4b13` ran `op.add_column('chat_message', 'data')` — `ACCESS EXCLUSIVE` — followed by a full `strpos(chat::text, '\u0000')` scan for ~5 min before entering `autocommit_block()`); (2) per-revision commits remove all-or-nothing chain semantics — a `55P03` lock timeout or error at revision N leaves revisions `1..N-1` committed while old pods keep serving, which is acceptable only when every intermediate revision is backward-compatible.
  - **Default mode (backward-compatible & lock-safe upgrades):** Pre-Deployment Argo CD Sync hook Job (`openwebui-db-migrations`, `sync-wave: "-2"`, `migrations.job.enabled: true`, `migrations.initContainer.enabled: false`) paired with `strategy.type: RollingUpdate` (`maxUnavailable: 0, maxSurge: 1`). Uses dedicated `migrations.resources` (`512Mi` req / `2Gi` limit in prod, `256Mi` req / `1Gi` limit in staging — avoids cold node spin-ups on packed prod nodes), least-privilege pod defaults (`automountServiceAccountToken: false`, omitting the `openwebui-sa` S3 IRSA account unless `migrations.job.serviceAccountName` is explicitly set), a lock-bounded `pg_try_advisory_lock` loop (`lockWaitTimeoutSeconds: 300`, 30s lock-holder heartbeat), `activeDeadlineSeconds: 7200` in prod (`1800` in staging), step-boundary stdout logs, and end-of-run structured JSON summary logs + OTLP traces/metrics to ClickStack (`ServiceName:openwebui-db-migrations`, `helper_job_last_run_status`, `openwebui_db_migration_duration_seconds`, `openwebui_db_migration_lock_wait_seconds`; live progress inside a single long revision comes from upstream migration logs rather than an in-flight ETA gauge). Serving replicas stay live while the Job completes before Wave 0 touches the Deployment. Moving migrations out of per-pod initContainers and rolling out with `maxSurge: 1` also avoids simultaneous multi-replica first-start races on pgvector index creation (`CREATE INDEX IF NOT EXISTS idx_document_chunk_file_id` threw a one-time `UniqueViolation` on `pg_class_relname_nsp_index` during v0.14.3's `Recreate` rollout when two replicas booted simultaneously).
  - **Argo CD retry amplification & HPA scale-out caveats:**
    - **Retry amplification (`retry.limit × backoffLimit`):** `argo/apps/{production,staging}/chat.yaml` sets `syncPolicy.retry.limit: 5` (exponential backoff `5s..3m`) and the Sync hook Job uses `hook-delete-policy: BeforeHookCreation` with `backoffLimit: 2`. Each Argo sync attempt runs up to `1 + 2 = 3` Job pods, so a persistent failure (e.g. repeated `55P03` lock timeouts, bad SQL, or an orphaned backend) can execute up to `(1 + 5) × (1 + 2) = 18` Job pods and emit 18 `helper_job_last_run_status=0` failure pulses before Argo marks the sync failed. Pause/disable auto-sync or resolve the blocker promptly if a migration Job fails deterministically.
    - **HPA scale-out behavior:** In Job mode (`migrations.job.enabled: true`, `initContainer.enabled: false`), HPA scale-out pods never run the migration initContainer (`ENABLE_DB_MIGRATIONS=false`); during a long wave `-2` Job, any HPA scale-out spawns pods on the *old* image until Wave 0 applies the new Deployment. In `initContainer` mode, every HPA scale-out pod runs `db-migrations` (fast ~0.6s no-op once at head, or waits up to `lockWaitTimeoutSeconds` if a migration is in progress).
  - **Mandatory backward-compatibility & lock-safety audit BEFORE relying on Job mode:** Because the Sync Job runs at wave `-2` while existing pods continue serving traffic, you **must** inspect every upstream Alembic migration between `current` and `target` first. **"Additive" alone is NOT sufficient**: only use Job mode + `RollingUpdate` when all migrations are both backward-compatible with currently running Open WebUI pods **and** free of **long-held DDL locks or large blocking backfills in the same run** (e.g., `CREATE INDEX` without `CONCURRENTLY` on large tables, table rewrites, `ADD COLUMN` followed by a multi-minute table scan inside the same revision like v0.14.3's `5e7a2c9d4b13` — which would still have blocked live `chat_message` queries ~5 min under Job mode — or multi-minute row-locking backfills on hot tables like `chat`/`note`/`message`, which would stall user requests silently while `/ready` stays green).
  - **Breaking / long-lock upgrade escape hatch (2-step Recreate → Restore):** If any upstream migration drops/renames columns, hashes credentials in place, rewrites `chat`/`api_key`/`user` rows incompatibly with old pods, or takes long-held DDL locks / large blocking backfills on hot tables:
    1. Check live prod table sizes (`pg_stat_user_tables` — e.g., `chat` is 14+ GB / 160k+ rows, `document_chunk` is 22+ GB) to estimate real prod duration instead of relying on staging timing.
    2. **Upgrade PR:** Set `migrations.job.enabled: false`, `migrations.initContainer.enabled: true`, `strategy.type: Recreate`, raise `progressDeadlineSeconds` (e.g., `7200`), **and either raise `migrations.lockWaitTimeoutSeconds` to at least the expected migration duration (e.g., `7200`) or temporarily run 1 replica** (in prod where `autoscaling.enabled: true` omits `Deployment.spec.replicas`, set **both** `autoscaling.minReplicas: 1` **and** `autoscaling.maxReplicas: 1`, or set `autoscaling.enabled: false` with `app.replicas: 1` — lowering `minReplicas` alone will not cap HPA scale-out or force immediate scale-down) so sibling waiting replicas do not time out every 300s, crash-loop with backoff, and fire `helper_job_last_run_status=0` alerts in ClickStack. Take a manual Aurora snapshot before merging. *(Note: Helm enforces a template `fail` if `strategy.type: Recreate` is combined with `migrations.job.enabled: true` so the wave `-2` Job can never mutate the schema before `Recreate` stops old pods.)*
    3. **Post-upgrade restore PR:** Immediately after prod is `Synced` + `Healthy`, revert to `migrations.job.enabled: true`, `migrations.initContainer.enabled: false`, `strategy.type: RollingUpdate` (`maxUnavailable: 0, maxSurge: 1`), `progressDeadlineSeconds: 600`, `migrations.lockWaitTimeoutSeconds: 300`, and steady-state replica/HPA bounds (`minReplicas: 2`, `maxReplicas: 5` in prod).
  - **Safely aborting an in-flight migration Job:** The advisory lock is held on an idle `psycopg2` session (`owui-mig:<pod>`), while Alembic executes SQL on a separate SQLAlchemy connection (`owui-mig-run:<pod>`). Deleting the Job terminates the pod and frees the advisory lock immediately, **even if an active SQL statement is still running on Aurora PostgreSQL**. Always inspect `pg_stat_activity` for `application_name LIKE 'owui-mig-run:%'` and terminate any orphaned active backend (`SELECT pg_terminate_backend(pid)`) before retrying (the runner also checks `pg_stat_activity` after acquiring the lock and refuses to start Alembic if an orphaned `owui-mig-run:%` backend is active). **Partial-state & `autocommit_block()` caveat:** Terminating the runner rolls back only an uncommitted SQL transaction. Prior committed revisions stay committed, and for revisions that use `op.get_context().autocommit_block()` (such as `5e7a2c9d4b13`), **every already-committed batch stays committed** (e.g., `chat` blobs already stripped of `history`) while `public.alembic_version` remains at the **previous** revision. Inspect `public.alembic_version` and recover a partially applied `autocommit_block()` data migration via either a **forward re-run** (when the revision is re-entrant, as `5e7a2c9d4b13` is via `_blob_has_history`) or an **Aurora RDS snapshot restore**.
  - Keep `startupProbe` (`/health`, >= 180s boot budget), `readinessProbe` (`/ready`), `livenessProbe` (`/health`), `PodDisruptionBudget` (`minAvailable: 1`), and `clickhouse-server` + Lago anti-affinity intact in both staging and prod.
- **Custom glue & hardening to re-verify on every upgrade:**
  1. **`charts/chat/scripts/sync-openwebui-config.py`** (runs as Argo `PostSync` hook Job `chat-config-syncer`):
     - Directly reads/writes PostgreSQL tables: `public.config`, `public.model`, `public.access_grant`, `public."user"`.
     - Invalidates Redis keys matching `{open-webui}:*models*`.
     - **Check upstream migrations & `config.py`** for any column renames, NOT NULL additions, JSON format changes in `config`/`model`, renamed `config` key prefixes (e.g., `task.model.*` → `system_model.*` in v0.14), or `access_grant` schema changes.
  2. **Models declarative schema (`charts/chat/models.yaml`) & custom DB functions:**
     - Confirm capability flags (`file_context: true`, `capabilities`, `builtinTools`, `filterIds`) and `visibility` still match Open WebUI's model schema.
     - Audit active rows in prod's `public.function` table (e.g., `sponsor_attribution_filter`, `data_flywheel_v2`, `schwizerdütsch_toggle`, `singlish_toggle`) against upstream plugin/hook API changes (such as `async def` requirements).
  3. **Long-term stability & security guardrails:**
     - Keep `STORAGE_LOCAL_CACHE="false"` when `STORAGE_PROVIDER=s3` so long-lived pods do not accumulate unbounded files in `/app/backend/data/uploads` on ephemeral disk.
     - Audit newly enabled default features/endpoints on every upgrade (past examples: disabling `orjson`, blocking `/api/v1/channels/webhooks` at ALB, setting `ENABLE_AUTOMATION_WEBHOOKS="false"`, and capping `CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS` / `SUBAGENTS_MAX_*`).
     - Run `python3 -m unittest discover -s charts/chat/tests -v` and `charts/ingress/tests`.
  4. **Companion services & integrations:**
     - Auth0 / OIDC login & signout redirect (`OAUTH_*`, `signoutRedirectUrl`).
     - S3 file uploads (`IRSA` role + bucket config).
     - Tika (`TIKA_SERVER_VERSION`) & SearXNG (`charts/chat/charts/searxng`) RAG/web-search integration.
     - OTel export to ClickStack (`OTEL_PYTHON_FASTAPI_EXCLUDED_URLS`, no noisy health traces).
- **Staging smoke tests (`https://chat.ai-staging.chat`):**
  - Sign in via Auth0/OIDC; verify model list matches `charts/chat/models.yaml` (and private RAG models stay hidden).
  - Send a streaming chat message; test web search (SearXNG) and file upload (S3 + Tika + RAG).
  - Confirm `openwebui-db-migrations` Job (or `db-migrations` initContainer in `Recreate` mode) and `chat-config-syncer` Job completed cleanly (`kubectl logs job/openwebui-db-migrations -n chat`, `kubectl logs job/chat-config-syncer -n chat`) and emitted OTel traces/metrics to ClickStack.

---

## 2. LiteLLM (`charts/platform/charts/litellm` + `forpublicai/litellm-v2`)

- **Upstream source:** `https://github.com/BerriAI/litellm/releases`
- **Custom fork & build:** `forpublicai/litellm-v2` → `.github/workflows/1_publicai_sync_and_build.yml` publishes `ghcr.io/forpublicai/litellm-v2:pai-v<upstream>-b<N>`.
- **Version pins to check & update:**
  1. `argo/environments/staging/platform-values.yaml` (`litellm.app.image.tag` and `lagoMetricsExporter.image.tag` if overridden)
  2. `argo/environments/prod/platform-values.yaml` (`litellm.app.image.tag` and `lagoMetricsExporter.image.tag` if overridden)
  3. `charts/platform/values.yaml` (`lagoMetricsExporter.image.tag` — note `lago-business-exporter` shares the `litellm-v2` image!)
  4. `charts/platform/templates/lago-metrics-exporter.yaml` (default fallback tag)
- **Database & migrations:**
  - Runs **Prisma migrations** (`USE_PRISMA_MIGRATE=True`) in the `litellm-migration` initContainer (`--skip_server_startup`) against the `litellm` DB in Aurora PostgreSQL 16.
  - Check upstream `schema.prisma` and `prisma/migrations/` between `current` and `target` for destructive changes, large table locks (e.g., `LiteLLM_SpendLogs`), or memory spikes (initContainer limit is `2Gi` by default).
- **Custom glue & hardening to re-verify on every upgrade:**
  1. **Custom Python modules mounted into LiteLLM:**
     - `charts/platform/charts/litellm/custom_auth.py` — **high-risk!** Calls internal LiteLLM `RouteChecks` methods (e.g., `RouteChecks._get_request_method` → `RouteChecks.get_request_method` changed in v1.106+). Always verify every imported/patched LiteLLM symbol against the new upstream source!
     - `charts/platform/charts/litellm/custom_lago_callback.py` — verify callback hooks (`async_log_success_event`, response usage fields, `/app/config.yaml` parsing) still emit accurate `public_ai_models` events to Lago.
     - `charts/platform/charts/litellm/custom_error_messages.py` and `custom_model_mode_guard.py`.
     - Run `python3 -m unittest discover -s charts/platform/charts/litellm/tests -v` and `python3 health-check/model-code-check.py`.
  2. **Telemetry & cardinality guardrails:**
     - Keep `litellm.otel.enableMetrics: false` (unless upstream fixed high-cardinality per-request attributes) to prevent OOMKills and OTel collector `RESOURCE_EXHAUSTED` loops.
     - Confirm Prometheus `/metrics` auth behavior (`require_auth_for_metrics_endpoint`) matches Prometheus & ClickStack scrape configs.
  3. **Proxy / XFF security settings:**
     - Confirm `use_x_forwarded_for`, `trusted_proxy_ranges`, `mcp_trusted_proxy_ranges`, and `mcp_xff_num_trusted_hops` remain valid in `general_settings`.
  4. **Config-cache restart:** LiteLLM loads `/app/config.yaml` at startup—always verify new pods rolled out (or run `kubectl rollout restart deployment/litellm -n platform`).
- **Staging smoke tests:**
  - `python3 health-check/litellm.py --staging`
  - Verify `litellm-migration` initContainer logs show clean Prisma migration (`kubectl logs -n platform <pod> -c litellm-migration`).
  - Test a chat completion + confirm Lago receives the usage event and `lago-business-exporter` stays healthy.

---

## 3. Lago (`charts/platform/charts/lago` + `forpublicai/lago-api`)

- **Upstream source:**
  - App/API: `https://github.com/getlago/lago/releases`
  - Helm chart: `https://github.com/getlago/lago-helm-charts/releases`
- **Custom fork & build:** `forpublicai/lago-api` → `.github/workflows/1_publicai_sync_and_build.yml` publishes `ghcr.io/forpublicai/lago-api:pai-v<upstream>-b<N>`.
- **Version pins to check & update (Lago has MULTIPLE coupled versions!):**
  1. `argo/environments/staging/platform-values.yaml` (`lago.version` AND `lago.image.tag`)
  2. `argo/environments/prod/platform-values.yaml` (`lago.version` AND `lago.image.tag`)
  3. `charts/platform/values.yaml` (`lago.version`)
  4. `charts/platform/charts/lago/Chart.yaml` (`version` and `appVersion`) + `charts/platform/Chart.yaml` (`lago` dependency `version`)
  5. Verify coupled images in `charts/platform/charts/lago/templates/`:
     - `api`, `worker`, `clock`, `billing-worker`, `payment-worker`, `webhook-worker`, `events-worker`, `events-consumer-worker`, `clock-worker`, `pdf-worker`, `migrate-db` → use `include "api-image"` (`lago.image`)
     - `front-deployment.yaml` → uses `getlago/front:v{{ .Values.version }}`
     - `events-processor-worker-deployment.yaml` → uses `getlago/lago-events-processor:v{{ .Values.version }}`
     - `pdf-deployment.yaml` → uses `getlago/lago-gotenberg:<version>` (if PDF enabled)
- **Database & migrations (SEV1 billing risk!):**
  - Runs Rails ActiveRecord migrations via `charts/platform/charts/lago/templates/migrate-job.yaml` (`platform-migrate-db`, Argo `Sync` hook, `sync-wave: "-1"`, `./scripts/migrate.sh`).
  - **ALWAYS take a manual Aurora snapshot before prod Lago DB migrations.**
  - Check upstream `db/migrate/` and Sidekiq worker queues: did upstream add new worker deployments/queues, rename environment variables, or change encryption/signing requirements (`ENCRYPTION_*`, `LAGO_RSA_PRIVATE_KEY`, `SECRET_KEY_BASE`)?
  - Diff upstream `lago-helm-charts` templates against `charts/platform/charts/lago/templates/` when bumping minor/major versions (remember to preserve Public AI customizations such as egress NetworkPolicies, IRSA, OTel env vars, `NEW_RELIC_AGENT_ENABLED=false`, and `LAGO_WEBHOOK_ALLOW_PRIVATE_URLS=false`).
- **Cross-service billing contracts:**
  - `charts/platform/lago-catalog.yaml` & `lago-catalog-syncer` PostSync Job (billable metrics, plans, charges).
  - `charts/platform/charts/litellm/custom_lago_callback.py` (`POST /api/v1/events`).
  - Zuplo gateway (`platform.publicai.co`): wallet balance, wallet top-up, customer provisioning, Stripe webhooks (`LAGO_API_KEY` + API response shapes).
  - `lago-business-exporter` (`charts/platform/scripts/lago-business-exporter.py`).
- **Staging smoke tests:**
  - Verify `platform-migrate-db` Job completed cleanly and all Lago worker deployments are `Ready` with zero Sidekiq crash loops.
  - Verify `lago-catalog-syncer` PostSync Job succeeded.
  - Verify Lago UI (`https://lago.ai-staging.chat`), API health (`platform-api-svc:3000`), event ingestion from LiteLLM, wallet balance lookup, and no duplicate or dropped billing events.

---

## 4. ClickStack & ClickStack Operators (`argo/apps/*/clickstack*.yaml`)

- **Upstream source:** `https://github.com/ClickHouse/ClickStack-helm-charts/releases` + ClickHouse Server/Keeper & HyperDX release notes.
- **Version pins:**
  - `argo/apps/{staging,production}/clickstack-operators.yaml` (`targetRevision`, sync-wave `1`)
  - `argo/apps/{staging,production}/clickstack.yaml` (`targetRevision`, sync-wave `2`)
  - Explicit image tags inside `argo/environments/{staging,prod}/clickstack-values.yaml` (ClickHouse Server, ClickHouse Keeper, HyperDX, `clickstack-otel-collector`, `opentelemetry-collector-contrib`).
- **Critical upgrade rules:**
  1. **Always upgrade `clickstack-operators` BEFORE `clickstack`** if operator/CRD versions change. Confirm `clickstack-operators` is `Synced` + `Healthy` and CRDs updated (`ServerSideApply=true`).
  2. **ClickHouse version jumps:** Check ClickHouse release notes for breaking SQL/settings/keeper changes and minimum step versions (avoid skipping multiple major ClickHouse releases without verifying Keeper & table compatibility).
  3. **Storage, PVC & permissions:**
     - Check ClickHouse PVC free space before upgrading.
     - Preserve our ClickHouse data-dir `chown` initContainer, `metrics_ts` TTL CronJob, OTel collector `startupProbe`, `wait-for-clickhouse` initContainer, and ClickHouse `Guaranteed` QoS sizing.
  4. **Run tests:** `python3 -m unittest discover -s charts/monitoring-resources/tests -v`.
- **Staging smoke tests:**
  - Verify ClickHouse Server, Keeper, HyperDX, and OTel Collector pods are `Ready` with no `CrashLoopBackOff` or permission errors.
  - Verify logs, traces, and metrics are actively ingesting and queryable in HyperDX/ClickStack UI, and alerts/dashboards still load.

---

## 5. Chatwoot (`charts/chatwoot`) & Listmonk (`charts/listmonk`)

- **Chatwoot:**
  - Upstream: `https://github.com/chatwoot/chatwoot/releases`
  - Pins: `argo/environments/staging/chatwoot-values.yaml`, `charts/chatwoot/values.yaml`, `charts/chatwoot/Chart.yaml`.
  - Migrations: Rails `db-migrate-job.yaml` against Aurora PostgreSQL (with `pgvector` extension) + non-cluster ElastiCache Redis. Check Ruby/Rails/pgvector/Redis version requirements and Sidekiq worker compatibility.
- **Listmonk:**
  - Upstream: `https://github.com/knadh/listmonk/releases`
  - Pins: `argo/environments/{staging,prod}/listmonk-values.yaml`, `charts/listmonk/values.yaml`, `charts/listmonk/Chart.yaml`.
  - Migrations: InitContainer runs `./listmonk --upgrade --yes --config ''`. Check upstream release notes for breaking config/env changes, template syntax changes, or Auth0/Cognito user-sync script (`charts/listmonk/scripts/`) API changes.

---

## 6. Argo CD & Terraform-Managed Addons (`terraform/`, `terraform_publicai/`)

- **Upstream source:** `https://github.com/argoproj/argo-helm/releases` and `https://github.com/argoproj/argo-cd/releases`
- **Version pins:** `terraform/16-argo.tf` (staging), `terraform_publicai/16-argo.tf` (prod).
- **Critical rules:**
  1. **Terraform PR-Only:** Run `terraform fmt -check` and `terraform validate` locally—**never** `terraform apply`.
  2. **Stage first:** Open and merge the staging Terraform PR (`terraform/16-argo.tf`) and verify staging Argo CD + all apps before opening the production PR (`terraform_publicai/16-argo.tf`).
  3. **Check resource ownership collisions & metrics targets:** Always check the `argo-helm` upgrade guide for renamed Services, CRD changes, RBAC changes, or Helm `timeout` needs (e.g., pruning conflicting custom Services in `monitoring-resources` *before* Terraform applies a new chart major version, and updating Prometheus/ClickStack scrape targets).
  4. **Check `ignoreDifferences` & notification configs:** Verify Argo CD Slack notifications (`#argo-alerts`) and custom `ignoreDifferences` rules still work post-upgrade.

---

## 7. Upstream Helm Charts & Auxiliary Workloads

Applies to: `prometheus`, `grafana`, `loki`, `promtail` (`argo/apps/{staging,production}/*.yaml`), `aws-load-balancer-controller` (`charts/load-balancer/Chart.yaml`), `metrics-server` (`charts/metrics-server/Chart.yaml`), `searxng`, `tika`, `cloudflared`.

- **Checklist:**
  1. Fetch upstream chart release notes AND app release notes for every version between `current` and `target`.
  2. For charts with `Chart.yaml` dependencies (`load-balancer`, `metrics-server`), run `helm dependency update` and commit updated `Chart.lock` / subchart tarball.
  3. **CRD check (`aws-load-balancer-controller`, `prometheus`, `loki`):** Helm does NOT automatically upgrade CRDs in `crds/` on `helm upgrade`! Check whether upstream modified CRDs and whether Argo CD syncs them (with `ServerSideApply=true`) or if CRDs must be applied/updated explicitly.
  4. **Check `ignoreDifferences`:** e.g., `load-balancer` ignores regenerated webhook TLS certs in Argo CD.
  5. **Avoid `:latest` drift:** Prefer immutable version tags (`searxng` currently uses `latest` in defaults—pin explicit tags when upgrading if possible).
  6. **Render & diff:** Run `helm template` with the target chart version and environment values file to inspect exact manifest diffs before pushing.

---

## 8. Standard Templates

### A. Pre-Edit Upgrade Risk & Action Brief

Use this summary at the end of Phase 2 before editing files:

```markdown
## Upgrade Brief: <Service> `<current>` → `<target>`

- **Pattern:** <In-repo image | Custom fork | External Helm chart | Terraform>
- **Upstream Releases Reviewed:** `<vA>` → `<vB>` (all intermediate versions checked: <list/links>)
- **Hop Strategy:** <Single hop | Multi-hop: vA → vX → vB>
- **Risk Level:** <Low | Medium | High>
- **Database Migrations:** <None | Backward-compatible & lock-safe | Breaking / long-lock / large-backfill — details>
- **Manual Aurora Snapshot Required (Prod)?** <Yes / No>
- **Pre-Upgrade Prerequisites:**
  1. <e.g., Add AWS Secrets Manager key X in us-east-1 & eu-central-2>
  2. <e.g., Upgrade clickstack-operators first / prune Service Y>
- **Helm / Values / Config Changes Needed:**
  - <File & change>
- **Custom Glue / Hook Impacts:**
  - <Verified compatible or required code/test changes>
- **Security / CVEs:** <GHSA/CVE fixed; new defaults audited>
- **Rollback Plan:** <Reversible via Git revert | Irreversible — requires RDS snapshot restore>
```

### B. Production Pull Request Template (Targeting `main`)

```markdown
## Summary
Upgrade **<Service>** from `<current_version>` to `<target_version>` in production.

- **Upstream releases:** <link to release notes / compare view>
- **Custom fork build (if applicable):** `<repo>@<commit>` → `<image:tag>`

## Changelog & Breaking-Change Audit (`<current>` → `<target>`)
- <Key feature / fix / CVE closed (GHSA-...)>
- <Breaking change or default flip and how we handled it>
- <Confirmed no breaking impact on custom glue/syncers/integrations>

## Database Migrations & Pre-Merge Prerequisites
- **Migrations:** <None / details of Alembic, Prisma, Rails, or ClickHouse migrations>
- **Pre-merge prerequisites:**
  - [ ] <e.g., Prod AWS Secrets Manager updated in `eu-central-2` (or N/A)>
  - [ ] <e.g., Manual Aurora snapshot created on `publicai-database-1` (or N/A)>
  - [ ] <e.g., Prerequisite PR #XXX merged and Argo CD `Synced` + `Healthy` (or N/A)>

## Changes Made
- `<path/to/file>`: <concise explanation>

## Staging Verification (`dev` / `staging-main-cluster`)
- **Deployed commit / tag:** `<sha>`
- **Argo CD status:** `Synced` + `Healthy`
- **Migration / Hook Jobs:** <e.g., `platform-migrate-db` succeeded in 12s; `chat-config-syncer` succeeded>
- **Automated checks:**
  - `helm lint` & `helm template` (staging + prod): PASS
  - Unit tests (`<command>`): PASS
  - `python3 health-check/model-code-check.py`: PASS
  - `python3 health-check/litellm.py --staging`: PASS (or N/A)
- **Functional E2E & Logs:** <Summary of live staging smoke tests + ClickStack/pod log check>

## Post-Merge Verification Plan (Production)
1. Watch Argo CD sync and pod/Job rollout in `prod-main-cluster` (`eu-central-2`).
2. Verify migration/hook Jobs complete cleanly and all pods are `Ready` with `0` restarts.
3. Run `<health-check command>` and smoke-test `<live URL/endpoint>`.
4. Monitor ClickStack error logs and pod RSS memory for 15–30 minutes.

## Rollback Plan
- **Rollback type:** <Reversible (Git revert) | Irreversible (DB snapshot restore)>
- **Steps:**
  1. Revert this PR on `main` (and re-sync Argo CD).
  2. *(If DB migration is irreversible)* Scale down `<service>` replicas and restore `publicai-database-1` from snapshot `<snapshot-id>`.
```
