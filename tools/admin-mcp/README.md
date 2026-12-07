# Public AI Super-Admin Tool & Local MCP Server (`publicai-admin`)

A local Python library, CLI, and **stdio MCP server** for Public AI super-admins to manage:

1. **Lago Prepaid Credits** — look up users by full or partial email (or UUID), inspect their `Prepaid Credits` wallet balance & recent transactions, gift free (`granted_credits`) top-ups, and verify the updated wallet balance.
2. **Zuplo API Rate-Limit Tiers** — inspect and update API key consumer `metadata.plan` (`free`, `plus`, `pro`, `enterprise`) in account `maroon_confused_gopher`, project `dev-portal-with-api-keys`.
3. **Unified User Profiles** — automatically links Lago customers (`external_id`) with Zuplo API consumers (`Subject` / `name`) so you see both billing balance and API rate-limit tier in a single lookup.

> **Security model:** This MCP runs **locally over stdio** — no cluster deployment or public endpoint is exposed. API keys stay on the super-admin's machine (in gitignored `tools/admin-mcp/.env` or shell environment), raw Zuplo API keys are never fetched (`include-api-keys=false`), and write operations default to dry-run previews until explicitly confirmed.

---

## 1. Prerequisites & Configuration

Requires [`uv`](https://docs.astral.sh/uv/) (Python 3.11+).

```bash
# Copy the example env file (tools/admin-mcp/.env is gitignored by root *.env)
cp tools/admin-mcp/.env.example tools/admin-mcp/.env
```

Edit `tools/admin-mcp/.env` and fill in your two super-admin keys:

```dotenv
LAGO_API_KEY=your-lago-admin-api-key
ZUPLO_API_KEY=your-zuplo-developer-api-key
```

Verify your configuration and confirm which Zuplo bucket is auto-resolved:

```bash
uv run --directory tools/admin-mcp publicai-admin status
```

If auto-discovery reports multiple buckets for `dev-portal-with-api-keys`, list them and pin `ZUPLO_BUCKET_NAME` in `.env`:

```bash
uv run --directory tools/admin-mcp publicai-admin buckets
```

---

## 2. Using with Claude Code (Automatic)

This repository includes a root [`.mcp.json`](../../.mcp.json) and a Claude skill at [`.claude/skills/user-credits-and-tiers/SKILL.md`](../../.claude/skills/user-credits-and-tiers/SKILL.md).

1. Fill in `tools/admin-mcp/.env` (step 1 above).
2. Open `chat.publicai.co` in Claude Code and approve the `publicai-admin` MCP server when prompted.
3. Ask Claude naturally, e.g.:
   - *"Look up `strawbsai` and show their wallet balance and API tier"*
   - *"Gift `$25` to `test23@strawbsai.com` for hackathon testing"*
   - *"Upgrade `test23@strawbsai.com` to the `pro` tier"*

Claude will inspect the user first, run a dry-run preview showing the target environment (`PRODUCTION` or `STAGING`), ask you to confirm, and then execute + verify the new balance or tier.

---

## 3. Using with Claude Desktop

Add this entry to your Claude Desktop config (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS, or `~/.config/Claude/claude_desktop_config.json` on Linux), replacing `/ABSOLUTE/PATH/TO/chat.publicai.co`:

```json
{
  "mcpServers": {
    "publicai-admin": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/ABSOLUTE/PATH/TO/chat.publicai.co/tools/admin-mcp",
        "publicai-admin-mcp"
      ]
    }
  }
}
```

Credentials are automatically loaded from `tools/admin-mcp/.env` (or you can add an `"env": { "LAGO_API_KEY": "...", "ZUPLO_API_KEY": "..." }` block inside the server config).

---

## 4. Using the CLI Directly

```bash
# Check active environment, endpoints, and resolved Zuplo bucket
uv run --directory tools/admin-mcp publicai-admin status

# List canonical rate-limit tiers
uv run --directory tools/admin-mcp publicai-admin tiers

# Search by full email, partial email, or UUID (joins Lago + Zuplo)
uv run --directory tools/admin-mcp publicai-admin lookup strawbsai
uv run --directory tools/admin-mcp publicai-admin lookup test23@strawbsai.com --transactions

# Preview (dry-run) or execute a credit gift (interactive confirmation by default)
uv run --directory tools/admin-mcp publicai-admin gift test23@strawbsai.com 10 --dry-run
uv run --directory tools/admin-mcp publicai-admin gift test23@strawbsai.com 10 --reason "Welcome bonus"

# Preview or execute a rate-limit tier update
uv run --directory tools/admin-mcp publicai-admin set-tier test23@strawbsai.com pro --dry-run
uv run --directory tools/admin-mcp publicai-admin set-tier test23@strawbsai.com pro

# Machine-readable JSON output for any command
uv run --directory tools/admin-mcp publicai-admin --json lookup test23@strawbsai.com
```

---

## 5. Production Default & Staging Override

The tool is **hardcoded to production** by default:
- Zuplo Account: `maroon_confused_gopher`
- Zuplo Project: `dev-portal-with-api-keys` (production bucket)
- Lago API URL: `https://lago-api.publicai.co`

To target **staging** (`https://lago-api.ai-staging.chat` + staging Zuplo bucket):
- **CLI:** pass `--staging` (`uv run --directory tools/admin-mcp publicai-admin --staging lookup ...`), or
- **Env var (CLI or MCP):** set `PUBLICAI_ADMIN_ENV=staging` (and optionally `LAGO_STAGING_API_KEY` + `ZUPLO_STAGING_BUCKET_NAME` in `tools/admin-mcp/.env`).

---

## 6. Rate-Limit Tiers

Defined in `platform.publicai.co/modules/user-rate-limiter.ts`:

| Tier | Rate Limit |
| :--- | :--- |
| `free` | 100 requests / minute |
| `plus` | 200 requests / minute |
| `pro` | 300 requests / minute |
| `enterprise` | 10,000 requests / minute |

---

## 7. Running Tests

```bash
uv run --directory tools/admin-mcp pytest
```
