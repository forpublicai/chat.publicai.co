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
* **Production (`eu-central-2`, account `901779868336`) — already provisioned via CLI:**
  * Account-default Protect Configuration: `protect-ddc818c8eaca4cdeb929500c7df76e0c` (41 target countries `ALLOW`, 204 countries `BLOCK`).
  * Origination Pool: `arn:aws:sms-voice:eu-central-2:901779868336:pool/pool-1943c74ed0454b6997d356e53093c90d` (pre-wired as `SMS_ORIGINATION_IDENTITY` in `terraform_publicai/22-phone-verify.tf`), combining `PUBLICAI` Alphanumeric Sender IDs across Europe/APAC and US/Canada Toll-Free number `+18669182193` (`phone-160a7b57975c47cbbe7ea64c69f44403`).
  * Pending AWS Console approvals:
    1. Exit SMS Sandbox + \$100/mo spend limit on AWS Support Case `179865878200981`.
    2. Submit one-time `US_TOLL_FREE_REGISTRATION` for `+18669182193` (required by US carriers before US/Canada SMS flows).

### 5. Populate AWS Secrets Manager
Update `staging/aichat/phone-verify/manual-secrets` (`us-east-1`) and `prod/publicai/phone-verify/manual-secrets` (`eu-central-2`) with real values (`SMS_ORIGINATION_IDENTITY` is already pre-populated with the prod Pool ARN in Terraform):
```json
{
  "TURNSTILE_SITE_KEY": "<cloudflare-turnstile-site-key>",
  "TURNSTILE_SECRET_KEY": "<cloudflare-turnstile-secret-key>",
  "PHONE_HASH_PEPPER": "<openssl rand -hex 32>",
  "SESSION_SECRET": "<openssl rand -hex 32>",
  "SMS_ORIGINATION_IDENTITY": "arn:aws:sms-voice:eu-central-2:901779868336:pool/pool-1943c74ed0454b6997d356e53093c90d"
}
```

### 6. Prod Cognito Callback URL (Already Completed)
`https://verify.publicai.co/auth/callback` (Allowed Callback URL) and `https://verify.publicai.co/` (Allowed Sign-out URL) have already been added to Cognito App Client `publicai-app` (`4c3er1ug19vpu5vdufaqsntqdc`) in `eu-central-2_Q868jeWwT`.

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
