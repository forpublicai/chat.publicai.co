# Listmonk Staging Setup Guide (Human Tasks)

This guide lists every manual step required to bring **Listmonk** live in **staging** (`us-east-1`, `ai-staging.chat`).

> **Important:** Complete Steps 1–4 **before** pushing/syncing the Argo CD changes so External Secrets Operator (ESO) can sync secrets on first boot without blocking pod startup.

---

## Architecture Summary (Staging)

| Component | Value |
|---|---|
| Namespace | `listmonk` |
| Admin UI (private `admin-group` ALB) | `https://listmonk.ai-staging.chat/admin` |
| Public subscriber/webhook endpoints (`public-group` ALB) | `https://mail.ai-staging.chat` (`/subscription`, `/link`, `/campaign`, `/public`, `/webhooks/service`, `/uploads`, `/api/public`) |
| Database | Existing staging RDS PostgreSQL (`listmonk` database, auto-created by `listmonk-db-initializer`) |
| Secrets | `staging/aichat/listmonk/manual-secrets` & `staging/aichat/listmonk/managed-secrets` (`us-east-1`) |
| User Sync | Hourly `CronJob` (`listmonk-user-sync`) pulling **verified** users from Cognito + Auth0 |
| SMTP | AWS SES (`email-smtp.us-east-1.amazonaws.com:587`) |

---

## Step 1: Apply Staging Terraform

Run Terraform in `terraform/` to create:
- AWS Secrets Manager secrets (`staging/aichat/listmonk/manual-secrets` and `staging/aichat/listmonk/managed-secrets`)
- Updated ESO IAM policy granting read access to the new secrets
- IRSA role `staging-ListmonkSync-IRSA-Role` (`cognito-idp:ListUsers` read-only on the staging Cognito User Pool)

```bash
cd terraform
terraform plan
terraform apply
```

Verify the output `listmonk_sync_irsa_role_arn` matches `arn:aws:iam::818561370924:role/staging-ListmonkSync-IRSA-Role` in `argo/environments/staging/listmonk-values.yaml`.

---

## Step 2: Create an Auth0 Machine-to-Machine (M2M) Application

1. Log into the **Auth0 Dashboard** (for your staging tenant — check whether staging uses `login.publicai.co` or a separate staging tenant, and update `userSync.auth0Domain` in `argo/environments/staging/listmonk-values.yaml` if different).
2. Go to **Applications → Applications → Create Application**.
   - Name: `Listmonk User Sync (Staging)`
   - Type: **Machine to Machine Applications**
3. Select the **Auth0 Management API** and grant **only** the `read:users` permission.
4. Click **Authorize** and copy:
   - **Client ID** → `AUTH0_CLIENT_ID`
   - **Client Secret** → `AUTH0_CLIENT_SECRET`

---

## Step 3: Configure AWS SES (us-east-1)

1. Open **AWS SES** in `us-east-1`:
   - Go to **Identities → Create identity → Domain**.
   - Verify `ai-staging.chat` (or `mail.ai-staging.chat`) by adding the generated **DKIM CNAME** records to your DNS provider.
   - Ensure your DNS has an SPF TXT record (`v=spf1 include:amazonses.com ~all`) and DMARC TXT record (`_dmarc.ai-staging.chat`).
2. Create SMTP credentials:
   - Go to **SMTP settings → Create SMTP credentials**.
   - Save the generated **SMTP Username** (`SMTP_USERNAME`) and **SMTP Password** (`SMTP_PASSWORD`).
   - Note the SMTP endpoint: `email-smtp.us-east-1.amazonaws.com` (Port `587`, STARTTLS).
3. *(If still in SES Sandbox)*: Verify any test recipient email addresses in SES, or request SES production access when ready to send to arbitrary addresses.
4. *(Recommended — Bounce & Complaint Handling)*:
   - In **AWS SNS** (`us-east-1`), create a Standard topic (e.g., `staging-listmonk-ses-bounces`).
   - Subscribe `https://mail.ai-staging.chat/webhooks/service/ses` (HTTPS) to the topic — **do this after Step 6** so Listmonk is live to auto-confirm the SNS subscription.
   - In **SES → Identities → your domain → Notifications**, attach the SNS topic to **Bounces** and **Complaints**.

---

## Step 4: Populate AWS Secrets Manager

Update `staging/aichat/listmonk/manual-secrets` in `us-east-1` with your real values (leave `LISTMONK_API_TOKEN` as placeholder until Step 7):

```bash
aws secretsmanager put-secret-value \
  --region us-east-1 \
  --secret-id "staging/aichat/listmonk/manual-secrets" \
  --secret-string '{
    "LISTMONK_ADMIN_USER": "admin",
    "LISTMONK_ADMIN_PASSWORD": "<STRONG_ADMIN_PASSWORD>",
    "LISTMONK_API_USER": "listmonk-sync",
    "LISTMONK_API_TOKEN": "placeholder-replace-in-console",
    "AUTH0_CLIENT_ID": "<AUTH0_M2M_CLIENT_ID>",
    "AUTH0_CLIENT_SECRET": "<AUTH0_M2M_CLIENT_SECRET>",
    "SMTP_USERNAME": "<SES_SMTP_USERNAME>",
    "SMTP_PASSWORD": "<SES_SMTP_PASSWORD>"
  }'
```

> **Note:** `LISTMONK_ADMIN_USER` and `LISTMONK_ADMIN_PASSWORD` are applied only during the **first-time** database initialization. Future password changes must be made in the Listmonk Admin UI.

---

## Step 5: Add DNS Records

Create two DNS CNAME/Alias records for `ai-staging.chat`:

| Record | Target | ALB Group |
|---|---|---|
| `listmonk.ai-staging.chat` | Existing `admin-group` ALB DNS name (same as `grafana.ai-staging.chat` / `argo.ai-staging.chat`) | `admin-group` |
| `mail.ai-staging.chat` | Existing `public-group` ALB DNS name (same as `chat.ai-staging.chat`) | `public-group` |

Confirm your staging ACM wildcard certificate covers `*.ai-staging.chat`.

---

## Step 6: Deploy via Git / Argo CD

1. Commit and push the changes to `dev`.
2. In Argo CD (`https://argo.ai-staging.chat`), confirm both apps sync cleanly:
   - `listmonk` (creates `listmonk` namespace, syncs ESO secrets, runs `listmonk-db-initializer`, starts `listmonk` pod)
   - `ingress-staging` (creates `listmonk-admin-ingress` on `admin-group` and `listmonk-public-ingress` on `public-group`)

Quick cluster verification:
```bash
aws eks update-kubeconfig --region us-east-1 --name staging-main-cluster
kubectl get externalsecret,pods,svc,cronjob -n listmonk
kubectl get ingress -n listmonk
```

---

## Step 7: One-Time Listmonk Admin UI Setup

1. Open **`https://listmonk.ai-staging.chat/admin`** and log in with `LISTMONK_ADMIN_USER` / `LISTMONK_ADMIN_PASSWORD`.
2. **Set Public Root URL** *(critical for split ALB)*:
   - Go to **Settings → General**.
   - Set **Root URL** to `https://mail.ai-staging.chat`.
   - Click **Save**.
   - Verify `https://mail.ai-staging.chat/admin` returns `404` (blocked on `public-group`), while `https://mail.ai-staging.chat/subscription/form` loads.
3. **Configure AWS SES SMTP**:
   - Go to **Settings → SMTP**.
   - Host: `email-smtp.us-east-1.amazonaws.com`
   - Port: `587`
   - Auth protocol: `LOGIN`
   - Username / Password: your SES `SMTP_USERNAME` / `SMTP_PASSWORD`
   - TLS: `STARTTLS`
   - Set **Settings → General → Default "From" email** to a verified address (e.g., `Public AI <noreply@ai-staging.chat>`).
   - Click **Test connection** to verify delivery.
4. **Create the API User for Hourly Sync**:
   - Go to **Users → + New**.
   - Type: **API**
   - Username: `listmonk-sync`
   - Role: **Super Admin** (or a role with `lists:manage_all` + `subscribers:manage_all`).
   - Copy the generated **API Token** and update `LISTMONK_API_TOKEN` in `staging/aichat/listmonk/manual-secrets` (AWS Secrets Manager).
   - Force ESO refresh (or wait up to 1 hour):
     ```bash
     kubectl annotate externalsecret listmonk-sync-secrets -n listmonk \
       force-sync=$(date +%s) --overwrite
     ```
5. **Enable SES Bounce Webhook** *(if using Step 3.4)*:
   - Go to **Settings → Bounces**, enable **Bounce processing** and **SES** webhook, then confirm your SNS subscription to `https://mail.ai-staging.chat/webhooks/service/ses`.

---

## Step 8: Test the User Sync Job

Trigger a manual run from the `CronJob` and inspect the logs:

```bash
kubectl create job --from=cronjob/listmonk-user-sync listmonk-user-sync-manual -n listmonk
kubectl logs -f job/listmonk-user-sync-manual -n listmonk
```

Expected log output:
```text
Cognito: scanned X accounts, matched Y eligible users.
Auth0: scanned A accounts, matched B eligible users.
Sync complete: created=... updated=... unchanged=... skipped_blocklisted=...
```

Verify in **`https://listmonk.ai-staging.chat/admin`** that the **Chat Users (Cognito)** and **API Developers (Auth0)** lists are populated with verified users only.
