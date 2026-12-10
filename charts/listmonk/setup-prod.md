# Listmonk Production Setup Guide (Human Tasks)

This guide lists every manual step required to bring **Listmonk** live in **production** (`eu-central-2`, `publicai.co`).

> **Important:** Complete Steps 1–4 **before** merging to `main` so External Secrets Operator (ESO) can sync secrets on first boot without blocking pod startup.

---

## Architecture Summary (Production)

| Component | Value |
|---|---|
| Namespace | `listmonk` |
| Admin UI (`admin-group` ALB) | `https://listmonk.publicai.co/admin` |
| Public subscriber/webhook endpoints (`public-group` ALB) | `https://mail.publicai.co` (`/subscription`, `/link`, `/campaign`, `/public`, `/webhooks/service`, `/uploads`, `/api/public`) |
| Database | Existing prod RDS PostgreSQL `publicai-database-1` (`listmonk` database, auto-created by `listmonk-db-initializer`) |
| Secrets | `prod/publicai/listmonk/manual-secrets` & `prod/publicai/listmonk/managed-secrets` (`eu-central-2`) |
| User Sync | Hourly `CronJob` (`listmonk-user-sync`) pulling **verified** users from Cognito (`eu-central-2_Q868jeWwT`) + Auth0 |
| SMTP | AWS SES (`email-smtp.<ses-region>.amazonaws.com:587`) |

---

## Step 1: Apply Production Terraform (`terraform_publicai/`)

Run Terraform (or merge the Terraform PR) in `terraform_publicai/` to create:
- `prod/publicai/listmonk/manual-secrets` and `prod/publicai/listmonk/managed-secrets`
- IRSA role `prod-ListmonkSync-IRSA-Role` (`cognito-idp:ListUsers` read-only on `eu-central-2_Q868jeWwT`)

*(ESO in prod already has wildcard access to `prod/publicai/*` in `terraform_publicai/14-secrets.tf`.)*

Verify output `listmonk_sync_irsa_role_arn` matches `arn:aws:iam::901779868336:role/prod-ListmonkSync-IRSA-Role` in `argo/environments/prod/listmonk-values.yaml`.

---

## Step 2: Create Production Auth0 Machine-to-Machine (M2M) App

1. Open the **production Auth0 tenant** in the Auth0 Dashboard.
2. Go to **Applications → Applications → Create Application**:
   - Name: `Listmonk User Sync (Prod)`
   - Type: **Machine to Machine Applications**
3. Select **Auth0 Management API** → check **`read:users`** → click **Authorize**.
   - *(Double-check under **Applications → APIs → Auth0 Management API → Machine to Machine Applications** that the toggle is ON and `read:users` is checked.)*
4. Copy **Client ID** (`AUTH0_CLIENT_ID`), **Client Secret** (`AUTH0_CLIENT_SECRET`), and the **canonical tenant Domain** (e.g., `*.auth0.com` shown on the M2M app's **Settings** tab — note that Auth0 Management API `audience` requires the canonical `*.auth0.com` domain if `login.publicai.co` is a custom domain; update `userSync.auth0Domain` in `argo/environments/prod/listmonk-values.yaml` accordingly).

---

## Step 3: Configure AWS SES (Production)

1. Open **Amazon SES** in your chosen production SES region (e.g., `eu-central-2` or `eu-central-1`):
   - Verify `publicai.co` (or `mail.publicai.co`) with DKIM, SPF, and DMARC DNS records.
   - Ensure SES is **out of Sandbox** (production access enabled).
2. Go to **SMTP settings → Create SMTP credentials** (e.g., `prod-listmonk-ses-smtp`):
   - Save **SMTP user name** (`AKIA...`) → `SMTP_USERNAME`
   - Save **SMTP password** → `SMTP_PASSWORD`
3. *(Recommended — Bounce & Complaint Handling)*:
   - In **AWS SNS** (same region as SES), create a Standard topic (e.g., `prod-listmonk-ses-bounces`).
   - After Step 6, subscribe `https://mail.publicai.co/webhooks/service/ses` (HTTPS) and attach the topic to **Bounces** and **Complaints** on your SES identity.

---

## Step 4: Populate AWS Secrets Manager (`eu-central-2`)

Update `prod/publicai/listmonk/manual-secrets` **before** merging to `main`:

```bash
aws secretsmanager put-secret-value \
  --region eu-central-2 \
  --secret-id "prod/publicai/listmonk/manual-secrets" \
  --secret-string '{
    "LISTMONK_ADMIN_USER": "admin",
    "LISTMONK_ADMIN_PASSWORD": "<STRONG_PROD_ADMIN_PASSWORD>",
    "LISTMONK_API_USER": "listmonk-sync",
    "LISTMONK_API_TOKEN": "placeholder-replace-in-console",
    "AUTH0_CLIENT_ID": "<PROD_AUTH0_M2M_CLIENT_ID>",
    "AUTH0_CLIENT_SECRET": "<PROD_AUTH0_M2M_CLIENT_SECRET>",
    "SMTP_USERNAME": "<SES_SMTP_USERNAME>",
    "SMTP_PASSWORD": "<SES_SMTP_PASSWORD>"
  }'
```

---

## Step 5: Add Route 53 DNS Records (`publicai.co`)

| Record | Target | ALB Group |
|---|---|---|
| `listmonk.publicai.co` | Existing prod `admin-group` ALB DNS name (same as `grafana.publicai.co` / `argo.publicai.co`) | `admin-group` |
| `mail.publicai.co` | Existing prod `public-group` ALB DNS name (same as `chat.publicai.co`) | `public-group` |

---

## Step 6: Merge PR to `main` & Verify Argo CD

Merge `dev` → `main` via PR and confirm both `listmonk` and `ingress-production` sync cleanly in `https://argo.publicai.co`:

```bash
aws eks update-kubeconfig --region eu-central-2 --name prod-main-cluster
kubectl get externalsecret,pods,svc,ingress,cronjob -n listmonk
```

---

## Step 7: One-Time Listmonk Admin UI Setup

1. Open **`https://listmonk.publicai.co/admin`** and log in with `LISTMONK_ADMIN_USER` / `LISTMONK_ADMIN_PASSWORD`.
2. **Settings → General**:
   - Set **Root URL** to `https://mail.publicai.co`.
   - Set **Default "From" email** to a verified address (e.g., `Public AI <noreply@publicai.co>`).
   - Click **Save**.
3. **Settings → SMTP**:
   - Host: `email-smtp.<ses-region>.amazonaws.com`, Port `587`, `LOGIN`, `STARTTLS`, with your SES `SMTP_USERNAME` / `SMTP_PASSWORD`.
   - Click **Test connection**.
4. **Users → + New** (for hourly user sync):
   - Type: **API**, Username: `listmonk-sync`, Role: **Super Admin** (or `lists:manage_all` + `subscribers:manage_all`).
   - Put the generated token into `LISTMONK_API_TOKEN` in `prod/publicai/listmonk/manual-secrets` (`eu-central-2`).
   - Force ESO refresh and run an initial sync:
     ```bash
     kubectl annotate externalsecret listmonk-sync-secrets -n listmonk force-sync=$(date +%s) --overwrite
     kubectl create job --from=cronjob/listmonk-user-sync listmonk-user-sync-initial -n listmonk
     kubectl logs -f job/listmonk-user-sync-initial -n listmonk
     ```
5. **Settings → Bounces**: Enable bounce processing + SES webhook, then confirm your SNS subscription to `https://mail.publicai.co/webhooks/service/ses`.
