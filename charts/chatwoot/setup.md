# Chatwoot Staging Setup Guide (Human Tasks)

This guide lists every manual step required to bring **Chatwoot** live in **staging** (`us-east-1`, `ai-staging.chat`).

> **Important:** Complete Steps 1–3 **before** merging/pushing to `dev` so External Secrets Operator (ESO) can sync secrets on first boot without blocking pod startup.

---

## Architecture Summary (Staging)

| Component | Value |
|---|---|
| Namespace | `chatwoot` |
| Public URL (`public-group` ALB) | `https://support.ai-staging.chat` |
| Database | Existing staging Aurora PostgreSQL 16 (`chatwoot` DB + `pgvector` extension, auto-created by `chatwoot-db-initializer`) |
| Redis | Existing staging non-cluster ElastiCache Redis 7.1 (`staging-aichat-non-cluster`, logical DB `/3`, TLS `rediss://`) |
| Attachments (ActiveStorage) | Dedicated S3 bucket `staging-aichat-chatwoot-attachments` via IRSA (`staging-Chatwoot-IRSA-Role`) |
| Secrets | `staging/aichat/chatwoot/manual-secrets` & `staging/aichat/chatwoot/managed-secrets` (`us-east-1`) |
| Outbound Email (SMTP) | AWS SES (`email-smtp.us-east-1.amazonaws.com:587`, STARTTLS) |
| Inbound Email | Connected directly in Chatwoot UI (Google Workspace / Microsoft 365 / IMAP) |

---

## Step 1: Apply Staging Terraform (`terraform/`)

Run Terraform in `terraform/` to create:
- Dedicated private S3 bucket `staging-aichat-chatwoot-attachments` + scoped IAM policy `staging-chatwoot-s3-access-policy`
- IRSA role `staging-Chatwoot-IRSA-Role` for `system:serviceaccount:chatwoot:chatwoot-sa`
- AWS Secrets Manager secrets `staging/aichat/chatwoot/manual-secrets` and `staging/aichat/chatwoot/managed-secrets`
- Updated ESO IAM policy granting read access to the new Chatwoot secrets

```bash
cd terraform
terraform plan
terraform apply
```

Verify the output `chatwoot_irsa_role_arn` matches `arn:aws:iam::818561370924:role/staging-Chatwoot-IRSA-Role` in `argo/environments/staging/chatwoot-values.yaml`.

---

## Step 2: Generate Keys & Populate AWS Secrets Manager (`us-east-1`)

Generate a Rails `SECRET_KEY_BASE` and the three `ACTIVE_RECORD_ENCRYPTION_*` keys (required by Chatwoot v4.6+ for MFA and encrypted channel credentials):

```bash
# 1. Generate SECRET_KEY_BASE (64-byte hex)
openssl rand -hex 64

# 2. Generate ActiveRecord encryption keys (or use three distinct `openssl rand -alphanumeric 32` values)
docker run --rm chatwoot/chatwoot:v4.20.3 bundle exec rails db:encryption:init
```

> **Warning:** Store these encryption keys securely. Rotating or losing `ACTIVE_RECORD_ENCRYPTION_*` later will make existing MFA secrets and channel tokens unreadable.

Populate `staging/aichat/chatwoot/manual-secrets` in `us-east-1` (you can reuse your staging SES SMTP credentials from Listmonk or create a dedicated SES SMTP credential):

```bash
aws secretsmanager put-secret-value \
  --region us-east-1 \
  --secret-id "staging/aichat/chatwoot/manual-secrets" \
  --secret-string '{
    "SECRET_KEY_BASE": "<64_BYTE_HEX>",
    "ACTIVE_RECORD_ENCRYPTION_PRIMARY_KEY": "<PRIMARY_KEY>",
    "ACTIVE_RECORD_ENCRYPTION_DETERMINISTIC_KEY": "<DETERMINISTIC_KEY>",
    "ACTIVE_RECORD_ENCRYPTION_KEY_DERIVATION_SALT": "<KEY_DERIVATION_SALT>",
    "SMTP_USERNAME": "<SES_SMTP_USERNAME>",
    "SMTP_PASSWORD": "<SES_SMTP_PASSWORD>"
  }'
```

Ensure `support@ai-staging.chat` (or the `ai-staging.chat` domain) is verified in AWS SES (`us-east-1`).

---

## Step 3: Add DNS Record

Create a DNS CNAME/Alias record for `ai-staging.chat`:

| Record | Target | ALB Group |
|---|---|---|
| `support.ai-staging.chat` | Existing `public-group` ALB DNS name (same as `chat.ai-staging.chat`) | `public-group` |

The existing staging wildcard ACM certificate (`*.ai-staging.chat`) already covers this subdomain.

---

## Step 4: Deploy via Git / Argo CD (`dev` branch)

1. Merge/push `feat/chatwoot-staging` to `dev`.
2. In Argo CD (`https://argo.ai-staging.chat`), confirm both apps sync cleanly:
   - `chatwoot` (syncs ESO secrets → runs `chatwoot-db-initializer` with `pgvector` → runs `chatwoot-db-migrate` (`rails db:chatwoot_prepare`) → starts `chatwoot-web` and `chatwoot-worker`)
   - `ingress-staging` (creates `chatwoot-public-ingress` on `public-group`)

Quick cluster verification:

```bash
aws eks update-kubeconfig --region us-east-1 --name staging-main-cluster
kubectl get externalsecret,jobs,pods,svc,ingress -n chatwoot
curl -fsS https://support.ai-staging.chat/api
```

---

## Step 5: Initial Bootstrap & Lock Down Signups

1. Open **`https://support.ai-staging.chat`** and create the initial Organization & Super Admin account.
2. Enable **MFA** for your Super Admin user.
3. **Disable public signups immediately** by setting `app.enableAccountSignup: "false"` in `argo/environments/staging/chatwoot-values.yaml` and pushing to `dev`.

---

## Step 6: Connect Your Support Email Inbox (Option B)

1. In Chatwoot, go to **Settings → Inboxes → Add Inbox → Email**.
2. Choose **Google** (Google Workspace OAuth), **Microsoft** (Microsoft 365 OAuth), or **Other Providers (IMAP/SMTP)** and connect your existing support mailbox.
3. Send a test email to that address and verify it arrives as a new conversation in Chatwoot, and that replying from Chatwoot delivers back to the sender.

---

## Step 7: Smoke-Test S3 Attachments & WebSockets

1. Open browser DevTools → Network → WS on `https://support.ai-staging.chat` and confirm `wss://support.ai-staging.chat/cable` connects cleanly (`101 Switching Protocols`).
2. Upload an image attachment in a test conversation and confirm the file appears in `s3://staging-aichat-chatwoot-attachments` (written via IRSA without static AWS keys).
3. Invite a test agent to confirm AWS SES outbound email delivery.
