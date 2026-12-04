"""Local stdio MCP server for Public AI super-admin Lago & Zuplo management.

Run via:
    uv run --directory tools/admin-mcp publicai-admin-mcp

Targets production (`maroon_confused_gopher` / `dev-portal-with-api-keys` and
`https://lago-api.publicai.co`) by default. Set `PUBLICAI_ADMIN_ENV=staging`
only when explicitly targeting staging.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .config import AdminConfig
from .models import PLAN_TIERS, PlanTier
from .service import AdminService

mcp = FastMCP(
    "publicai-admin",
    instructions=(
        "Public AI Super-Admin MCP server for Lago prepaid credits and Zuplo API "
        "consumer rate-limit tiers. Defaults to PRODUCTION unless PUBLICAI_ADMIN_ENV=staging. "
        "ALWAYS call lookup_user first to verify the target user, wallet balance, and current "
        "tier. Write tools (gift_credits, set_user_tier) default to confirm=False (dry-run "
        "preview); ONLY pass confirm=True after explicit super-admin approval of the exact "
        "environment, user email/UUID, and change."
    ),
)


def _make_service() -> AdminService:
    return AdminService(AdminConfig.from_env())


@mcp.tool()
def get_environment_status() -> dict[str, Any]:
    """Show the active environment (production or staging), endpoints, resolved Zuplo bucket, and safety cap.

    Never returns raw API key values — only booleans indicating whether keys are configured.
    """
    with _make_service() as svc:
        return svc.get_status()


@mcp.tool()
def list_plan_tiers() -> dict[str, Any]:
    """List the canonical Public AI API rate-limit tiers (matching platform.publicai.co/modules/user-rate-limiter.ts)."""
    return {
        "tiers": [info.model_dump() for info in PLAN_TIERS.values()],
    }


@mcp.tool()
def list_zuplo_buckets() -> dict[str, Any]:
    """List all Zuplo API key buckets in account `maroon_confused_gopher`."""
    with _make_service() as svc:
        buckets = svc.list_zuplo_buckets()
        return {
            "environment": svc.config.environment,
            "account": svc.config.zuplo_account_name,
            "project": svc.config.zuplo_project_name,
            "buckets": [b.model_dump() for b in buckets],
        }


@mcp.tool()
def lookup_user(
    query: str,
    include_transactions: bool = False,
) -> dict[str, Any]:
    """Search for a user by full email, partial email, or UUID across both Lago and Zuplo.

    Joins the Lago customer/prepaid-credits wallet and the Zuplo API key consumer
    (rate-limit tier + metadata) into a unified profile.

    Args:
        query: Email address, partial email substring (e.g. "strawbsai" or "alice@"), or user UUID.
        include_transactions: When True, also include up to 10 recent Lago wallet transactions.
    """
    with _make_service() as svc:
        profiles = svc.lookup_users(
            query,
            include_transactions=include_transactions,
        )
        return {
            "environment": svc.config.environment,
            "query": query,
            "match_count": len(profiles),
            "users": [p.model_dump() for p in profiles],
        }


@mcp.tool()
def gift_credits(
    identifier: str,
    amount_usd: float,
    reason: str = "Admin Credit Gift",
    confirm: bool = False,
) -> dict[str, Any]:
    """Gift free (granted) prepaid credits to a user's Lago wallet and verify the updated balance.

    Uses Lago `granted_credits` (with `paid_credits: "0.0"`) so no Stripe charge is created.

    Args:
        identifier: Exact user email address or user UUID (Lago external_id / Zuplo Subject).
        amount_usd: Dollar amount to gift (e.g., 10 or 100). Must be positive and <= PUBLICAI_MAX_GIFT_USD.
        reason: Transaction description recorded in Lago (default: "Admin Credit Gift").
        confirm: Safety guard. Leave False to preview the exact change (dry run); pass True ONLY after the super-admin confirms.
    """
    with _make_service() as svc:
        result = svc.gift_credits(
            identifier,
            amount_usd,
            reason=reason,
            confirm=confirm,
        )
        return result.model_dump()


@mcp.tool()
def set_user_tier(
    identifier: str,
    tier: PlanTier,
    confirm: bool = False,
) -> dict[str, Any]:
    """Update a user's Zuplo API consumer `metadata.plan` to a predefined rate-limit tier.

    Preserves any other metadata fields on the Zuplo consumer and re-fetches to verify.

    Args:
        identifier: Exact user email address or user UUID (Zuplo consumer Subject).
        tier: Target tier: "free" (100/m), "plus" (200/m), "pro" (300/m), or "enterprise" (10,000/m).
        confirm: Safety guard. Leave False to preview the change (dry run); pass True ONLY after the super-admin confirms.
    """
    with _make_service() as svc:
        result = svc.set_user_tier(
            identifier,
            tier,
            confirm=confirm,
        )
        return result.model_dump()


def main() -> None:
    """Start the local stdio MCP server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
