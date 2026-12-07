---
name: user-credits-and-tiers
description: Super-admin workflow for looking up Public AI users across Lago and Zuplo, inspecting prepaid credit wallet balances, gifting granted credits, and updating Zuplo API rate-limit plan tiers (free, plus, pro, enterprise). Use whenever asked to look up a user's credits/tier, top up or gift Lago credits, or change a user's API rate-limit tier.
---

# Skill: Managing User Prepaid Credits (Lago) & API Rate-Limit Tiers (Zuplo)

Use this skill whenever a Public AI super-admin wants to look up a user, check their prepaid credits wallet balance, gift extra credits in Lago, or change their API rate-limit tier in Zuplo.

---

## Available Interfaces (Prefer MCP, Fall Back to CLI)

1. **Local MCP Server (`publicai-admin`, configured in `.mcp.json`)** — preferred when available:
   - `get_environment_status()` — check active environment (`production` vs `staging`), endpoints, resolved Zuplo bucket, and max gift cap.
   - `list_zuplo_buckets()` — list key buckets in account `maroon_confused_gopher`.
   - `list_plan_tiers()` — list canonical tier rate limits.
   - `lookup_user(query, include_transactions=False)` — search by full email, partial email, or user UUID; joins Lago wallet + Zuplo API consumer.
   - `gift_credits(identifier, amount_usd, reason="Admin Credit Gift", confirm=False)` — gift free `granted_credits` (no Stripe charge) and re-fetch wallet to verify.
   - `set_user_tier(identifier, tier, confirm=False)` — merge & update `metadata.plan` on the Zuplo consumer and verify.

2. **CLI Fallback** (if the MCP server isn't connected in the current session):
   ```bash
   uv run --directory tools/admin-mcp publicai-admin status
   uv run --directory tools/admin-mcp publicai-admin lookup "<email-or-partial>" [--transactions]
   uv run --directory tools/admin-mcp publicai-admin gift "<exact-email-or-uuid>" <amount> --reason "<reason>" --dry-run
   uv run --directory tools/admin-mcp publicai-admin set-tier "<exact-email-or-uuid>" <free|plus|pro|enterprise> --dry-run
   ```
   Pass `--staging` on the CLI (or `PUBLICAI_ADMIN_ENV=staging`) **only** when the super-admin explicitly asks to operate on staging.

---

## Hardcoded Targets & Rate-Limit Tiers

- **Default environment:** `production` (never switch to staging unless explicitly requested).
- **Zuplo account / project:** `maroon_confused_gopher` / `dev-portal-with-api-keys`.
- **Identity link:** Zuplo consumer `Subject` (`name`, UUID) == Lago `external_customer_id`.
- **Prepaid wallet:** Matches `"Prepaid Credits"` / `"prepaid_credits"` / `"perpaid_credits"` (active wallet).
- **Predefined tiers** (from `platform.publicai.co/modules/user-rate-limiter.ts`):
  - `free` — 100 requests / minute
  - `plus` — 200 requests / minute
  - `pro` — 300 requests / minute
  - `enterprise` — 10,000 requests / minute

---

## Mandatory Safe Workflow

Follow these steps strictly on every request:

1. **Verify Environment & Look Up User First**
   - Call `lookup_user(query=...)` (with `include_transactions=True` if the admin asks about recent top-ups or spend).
   - Present a concise summary showing:
     - Active environment (`PRODUCTION` or `STAGING`)
     - Email(s) & User UUID (`Subject` / Lago `external_id`)
     - Lago prepaid wallet name, current ongoing balance (`$X.XX USD`), and any warnings
     - Zuplo current plan tier & rate limit (`free` / `plus` / `pro` / `enterprise`) and metadata
   - If multiple users match a partial email, list them clearly and ask the admin which exact user to act on. **Never guess.**

2. **Dry-Run Preview Before Any Mutation**
   - Before gifting credits or changing a tier, call `gift_credits(..., confirm=False)` or `set_user_tier(..., confirm=False)` (or `--dry-run` via CLI).
   - Show the admin the exact preview:
     - Target environment (`PRODUCTION` vs `STAGING`)
     - Target user email & UUID
     - Exact change (e.g., `+$25.00 USD granted credits, $2.00 -> $27.00` or `plan: free -> pro (300 req/min)`)
   - Wait for explicit confirmation from the super-admin before executing.

3. **Execute & Report Verified Post-State**
   - After confirmation, call with `confirm=True` (or `--yes` via CLI).
   - Always report the verified result returned by the tool:
     - For `gift_credits`: `balance_before`, `amount_gifted`, `balance_after`, `transaction_id`, and `verified`.
     - For `set_user_tier`: `previous_plan`, `new_plan`, new rate limit, resulting `metadata`, and `verified`.

---

## Troubleshooting Missing Credentials

If a tool reports missing `LAGO_API_KEY` or `ZUPLO_API_KEY`, guide the admin to:
```bash
cp tools/admin-mcp/.env.example tools/admin-mcp/.env
```
and populate `LAGO_API_KEY` and `ZUPLO_API_KEY` in `tools/admin-mcp/.env` (which is gitignored). **Never** ask the user to paste secrets into tracked files or print API keys back in chat.
