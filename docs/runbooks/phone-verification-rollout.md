# Phone Verification Gate (`verify.publicai.co`) — Rollout Runbook

This service gates newly registered Open WebUI accounts (both Cognito email/password and Google OAuth) behind a one-time SMS PIN verification using **AWS End User Messaging SMS (`pinpoint-sms-voice-v2`)**, **DynamoDB**, and **Cloudflare Turnstile**.

Existing users already in Open WebUI (`role = 'user'` or `'admin'`) are **not** affected.

## Architecture Summary

1. Open WebUI sets `DEFAULT_USER_ROLE=pending`, showing new signups an overlay pointing to `https://verify.publicai.co` (or `https://verify.ai-staging.chat`).
2. `phone-verify` authenticates the user via Cognito OIDC (Authorization Code + PKCE), validates Cloudflare Turnstile, enforces E.164 + DynamoDB rate limits, sends a 6-digit transactional SMS via AWS End User Messaging, and stores only an `HMAC-SHA256` hash of the phone number in DynamoDB (`TransactWriteItems`) to enforce **1 phone = 1 account** without storing plaintext phone numbers.
3. Once verified, `phone-verify` promotes the user from `pending` to `user` in Open WebUI's PostgreSQL database using the existing least-privilege `chat-secrets` `DATABASE_URL` (`openwebui_app` role in prod).

---

## Step-by-Step Activation Checklist (Staging First, Then Prod)

### 1. Apply Terraform IaC
* **Staging:** Push a `v*` tag (triggers `.github/workflows/staging-terraform.yaml`) to provision:
  * DynamoDB table `staging-aichat-phone-verify`
  * AWS End User Messaging Configuration Set `staging-aichat-phone-verify-sms` & opt-out list
  * IRSA role `staging-PhoneVerify-IRSA-Role`
  * AWS Secrets Manager secret `staging/aichat/phone-verify/manual-secrets`
  * Staging Cognito callback URL `https://verify.ai-staging.chat/auth/callback`
* **Production:** Push a `prod-v*` tag (triggers `.github/workflows/production-terraform.yaml`) to provision the equivalent `prod-publicai-*` resources in `eu-central-2`.

### 2. Build and Push the Container Image
* Merging to `main` automatically runs `.github/workflows/build-phone-verify.yaml` (or trigger it manually via `workflow_dispatch`) to publish `ghcr.io/forpublicai/chat.publicai.co/phone-verify:latest`.

### 3. Configure Cloudflare Turnstile (Free)
* In the Cloudflare dashboard → **Turnstile** → **Add Widget**:
  * Hostnames: `verify.ai-staging.chat` (staging widget) and `verify.publicai.co` (prod widget).
  * Mode: **Managed**.
* Copy the **Site Key** and **Secret Key**.

### 4. Configure AWS End User Messaging SMS
* **Sandbox testing (staging):** In AWS Console → **AWS End User Messaging** (`us-east-1` for staging, `eu-central-2` for prod) → **Sandbox**, add your test mobile numbers as verified destination numbers.
* **Production launch:**
  1. Request **Production access** (exit SMS Sandbox) via AWS Support / End User Messaging console.
  2. Set a **Monthly SMS Spend Limit** (e.g., `$100`–`$200` initial cap) and enable **AWS SMS Protect** (Protect Configuration) to block SMS pumping / high-risk countries.
  3. Register your **Origination Identity** (e.g., Alphanumeric Sender ID `PublicAI` for Europe/UK, and/or US 10DLC / Toll-Free number if supporting US users). Record its ARN or Sender ID string for `SMS_ORIGINATION_IDENTITY`.

### 5. Populate AWS Secrets Manager
Update `staging/aichat/phone-verify/manual-secrets` (`us-east-1`) and `prod/publicai/phone-verify/manual-secrets` (`eu-central-2`) with real values:
```json
{
  "TURNSTILE_SITE_KEY": "<cloudflare-turnstile-site-key>",
  "TURNSTILE_SECRET_KEY": "<cloudflare-turnstile-secret-key>",
  "PHONE_HASH_PEPPER": "<openssl rand -hex 32>",
  "SESSION_SECRET": "<openssl rand -hex 32>",
  "SMS_ORIGINATION_IDENTITY": "<origination-arn-or-sender-id>"
}
```
*(Leave `SMS_ORIGINATION_IDENTITY` as `placeholder-replace-in-console` or blank only while using a default pool/sandbox without an explicit identity.)*

### 6. Add Prod Cognito Callback URL
Because the production Cognito User Pool Client (`4c3er1ug19vpu5vdufaqsntqdc` in `eu-central-2_Q868jeWwT`) is referenced as a data source in Terraform, add the verify callback URL once in AWS Cognito Console → **App clients** → `publicai-app` → **Login pages**:
* **Allowed callback URLs:** add `https://verify.publicai.co/auth/callback`
* **Allowed sign-out URLs:** add `https://verify.publicai.co/`

### 7. Add DNS Record & Enable in Argo CD
1. Point `verify.ai-staging.chat` (staging) / `verify.publicai.co` (prod) to the `public-group` ALB (proxied through Cloudflare in prod, matching `chat.publicai.co`).
2. In a small follow-up PR (test on `dev`/staging first):
   * Set `phoneVerify.enabled: true` in `argo/environments/<env>/chat-values.yaml`
   * Set `verify-public-ingress` `enabled: true` in `argo/environments/<env>/ingress-values.yaml`
   * Verify `https://verify.<domain>/readyz` returns `{"status":"ready"}` and test a full signup flow.
   * Flip `open-webui.app.auth.defaultUserRole: "pending"` in `argo/environments/<env>/chat-values.yaml`.

## Rollback
To disable the gate immediately without data loss:
1. Revert `open-webui.app.auth.defaultUserRole` back to `"user"` in `argo/environments/<env>/chat-values.yaml` (restores immediate chat access for new signups).
2. Optionally set `phoneVerify.enabled: false` and `verify-public-ingress` `enabled: false`.
