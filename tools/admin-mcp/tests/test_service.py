"""Unit tests for publicai_admin config, Lago/Zuplo clients, AdminService, CLI, and MCP tools."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from publicai_admin.cli import main as cli_main
from publicai_admin.config import (
    LAGO_PROD_API_URL,
    LAGO_STAGING_API_URL,
    ZUPLO_ACCOUNT_NAME,
    ZUPLO_PROJECT_NAME,
    AdminConfig,
    ConfigurationError,
)
from publicai_admin.lago import LagoClient
from publicai_admin.mcp_server import mcp as mcp_server
from publicai_admin.service import (
    AdminService,
    AmbiguousUserError,
    SafetyLimitError,
    UserNotFoundError,
)
from publicai_admin.zuplo import ZuploClient, ZuploError


USER_UUID = "44ac0499-d1ef-4aa3-88d0-69e6a0e66580"
OTHER_UUID = "11111111-2222-3333-4444-555555555555"


def make_config(
    *,
    environment: str = "production",
    zuplo_bucket_override: str | None = None,
    max_gift_usd: float = 500.0,
) -> AdminConfig:
    return AdminConfig(
        environment=environment,  # type: ignore[arg-type]
        lago_api_url=LAGO_STAGING_API_URL if environment == "staging" else LAGO_PROD_API_URL,
        lago_api_key="lago-secret-test-token",
        zuplo_api_base="https://dev.zuplo.com/v1",
        zuplo_account_name=ZUPLO_ACCOUNT_NAME,
        zuplo_project_name=ZUPLO_PROJECT_NAME,
        zuplo_api_key="zuplo-secret-test-token",
        zuplo_bucket_override=zuplo_bucket_override,
        max_gift_usd=max_gift_usd,
        wallet_name="Prepaid Credits",
    )


class FakeBackend:
    """Stateful in-memory mock for Lago + Zuplo HTTP APIs."""

    def __init__(self, *, wallet_name: str = "Prepaid Credits") -> None:
        self.wallet_balance = 12.50
        self.wallet_name = wallet_name
        self.transactions: list[dict[str, Any]] = [
            {
                "lago_id": "tx-welcome-1",
                "transaction_type": "inbound",
                "transaction_status": "granted",
                "status": "settled",
                "amount": "0.0",
                "credit_amount": "2.0",
                "name": "Welcome to Public AI!",
                "created_at": "2026-11-01T10:00:00Z",
            }
        ]
        self.consumers: dict[str, dict[str, Any]] = {
            USER_UUID: {
                "id": "csmr_1",
                "name": USER_UUID,
                "description": "Primary test key",
                "managers": [{"email": "test23@strawbsai.com", "sub": "auth0|123"}],
                "tags": {"email": "test23@strawbsai.com", "sub": "auth0|123"},
                "metadata": {"plan": "free", "org": "strawbs"},
            },
            OTHER_UUID: {
                "id": "csmr_2",
                "name": OTHER_UUID,
                "description": "Second strawbs user",
                "managers": [{"email": "alice@strawbsai.com", "sub": "auth0|456"}],
                "tags": {"email": "alice@strawbsai.com", "sub": "auth0|456"},
                "metadata": {"plan": "plus"},
            },
        }
        self.customers: dict[str, dict[str, Any]] = {
            USER_UUID: {
                "lago_id": "lago-cust-1",
                "external_id": USER_UUID,
                "email": "test23@strawbsai.com",
                "name": "Test 23",
                "currency": "USD",
            },
            OTHER_UUID: {
                "lago_id": "lago-cust-2",
                "external_id": OTHER_UUID,
                "email": "alice@strawbsai.com",
                "name": "Alice",
                "currency": "USD",
            },
        }
        self.buckets: list[dict[str, Any]] = [
            {
                "id": "bckt_prod_123",
                "name": "dev-portal-with-api-keys-production",
                "description": "Production API keys",
                "tags": {},
            },
            {
                "id": "bckt_stage_456",
                "name": "dev-portal-with-api-keys-staging",
                "description": "Staging API keys",
                "tags": {},
            },
        ]
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        path = request.url.path

        # --- Lago mock ---
        if host in ("lago-api.publicai.co", "lago-api.ai-staging.chat"):
            if request.method == "GET" and path == "/api/v1/customers":
                term = (request.url.params.get("search_term") or "").lower()
                matched = [
                    c
                    for c in self.customers.values()
                    if term in (c.get("email") or "").lower()
                    or term in (c.get("name") or "").lower()
                    or term in c["external_id"].lower()
                ]
                return httpx.Response(200, json={"customers": matched, "meta": {"next_page": None}})

            if request.method == "GET" and path.startswith("/api/v1/customers/"):
                ext_id = path.split("/")[-1]
                cust = self.customers.get(ext_id)
                if not cust:
                    return httpx.Response(404, json={"error": "Not Found"})
                return httpx.Response(200, json={"customer": cust})

            if request.method == "GET" and path == "/api/v1/wallets":
                ext_id = request.url.params.get("external_customer_id")
                if ext_id not in self.customers:
                    return httpx.Response(404, json={"error": "Not Found"})
                return httpx.Response(
                    200,
                    json={
                        "wallets": [
                            {
                                "lago_id": f"wallet-{ext_id}",
                                "name": self.wallet_name,
                                "status": "active",
                                "currency": "USD",
                                "rate_amount": "1.0",
                                "credits_ongoing_balance": f"{self.wallet_balance:.2f}",
                                "credits_balance": f"{self.wallet_balance:.2f}",
                                "consumed_credits": "4.50",
                                "ongoing_balance_cents": int(round(self.wallet_balance * 100)),
                            }
                        ]
                    },
                )

            if request.method == "GET" and path.endswith("/wallet_transactions"):
                return httpx.Response(200, json={"wallet_transactions": self.transactions})

            if request.method == "POST" and path == "/api/v1/wallet_transactions":
                body = json.loads(request.content.decode())["wallet_transaction"]
                assert body["paid_credits"] == "0.0"
                granted = float(body["granted_credits"])
                self.wallet_balance = round(self.wallet_balance + granted, 2)
                tx = {
                    "lago_id": f"tx-gift-{len(self.transactions) + 1}",
                    "transaction_type": "inbound",
                    "transaction_status": "granted",
                    "status": "settled",
                    "amount": "0.0",
                    "credit_amount": body["granted_credits"],
                    "name": body["name"],
                    "created_at": "2026-12-04T15:00:00Z",
                }
                self.transactions.insert(0, tx)
                return httpx.Response(200, json={"wallet_transactions": [tx]})

        # --- Zuplo mock ---
        if host == "dev.zuplo.com":
            # Security invariant: never request raw API keys
            assert request.url.params.get("include-api-keys") != "true"

            if request.method == "GET" and path == f"/v1/accounts/{ZUPLO_ACCOUNT_NAME}/key-buckets":
                return httpx.Response(
                    200,
                    json={"data": self.buckets, "limit": 100, "offset": 0, "total": len(self.buckets)},
                )

            if "/consumers" in path:
                parts = path.split("/consumers")
                tail = parts[1]
                if request.method == "GET" and tail == "":
                    mgr_email = request.url.params.get("manager-email")
                    items = list(self.consumers.values())
                    if mgr_email:
                        items = [
                            c
                            for c in items
                            if any(m["email"].lower() == mgr_email.lower() for m in c["managers"])
                        ]
                    return httpx.Response(
                        200,
                        json={"data": items, "limit": 1000, "offset": 0, "total": len(items)},
                    )

                subject = tail.lstrip("/")
                if request.method == "GET":
                    consumer = self.consumers.get(subject)
                    if not consumer:
                        return httpx.Response(404, json={"error": "Not Found"})
                    return httpx.Response(200, json=consumer)

                if request.method == "PATCH":
                    consumer = self.consumers.get(subject)
                    if not consumer:
                        return httpx.Response(404, json={"error": "Not Found"})
                    patch_body = json.loads(request.content.decode())
                    consumer["metadata"] = patch_body["metadata"]
                    return httpx.Response(200, json=consumer)

        return httpx.Response(404, json={"error": f"Unhandled mock route: {request.method} {request.url}"})

    def make_service(self, **cfg_kwargs: Any) -> AdminService:
        cfg = make_config(**cfg_kwargs)
        http_client = httpx.Client(transport=httpx.MockTransport(self.handler))
        return AdminService(
            cfg,
            lago=LagoClient(cfg, http_client=http_client),
            zuplo=ZuploClient(cfg, http_client=http_client),
        )


def test_config_defaults_and_staging_override(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "PUBLICAI_ADMIN_ENV",
        "LAGO_API_URL",
        "LAGO_STAGING_API_URL",
        "LAGO_API_KEY",
        "LAGO_STAGING_API_KEY",
        "ZUPLO_API_KEY",
        "ZP_DEVELOPER_API_KEY",
        "ZUPLO_BUCKET_NAME",
        "ZUPLO_STAGING_BUCKET_NAME",
        "ZP_API_KEY_SERVICE_BUCKET_NAME",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("LAGO_API_KEY", "prod-lago-secret")
    monkeypatch.setenv("LAGO_STAGING_API_KEY", "stage-lago-secret")
    monkeypatch.setenv("ZUPLO_API_KEY", "zuplo-secret")

    prod_cfg = AdminConfig.from_env(load_dotenv_file=False)
    assert prod_cfg.environment == "production"
    assert prod_cfg.lago_api_url == LAGO_PROD_API_URL
    assert prod_cfg.lago_api_key == "prod-lago-secret"
    assert prod_cfg.zuplo_account_name == "maroon_confused_gopher"
    assert prod_cfg.zuplo_project_name == "dev-portal-with-api-keys"

    # safe_status must NEVER expose secrets
    status_json = json.dumps(prod_cfg.safe_status())
    assert "prod-lago-secret" not in status_json
    assert "zuplo-secret" not in status_json
    assert prod_cfg.safe_status()["lago_api_key_configured"] is True

    stage_cfg = AdminConfig.from_env(env_override="staging", load_dotenv_file=False)
    assert stage_cfg.environment == "staging"
    assert stage_cfg.lago_api_url == LAGO_STAGING_API_URL
    assert stage_cfg.lago_api_key == "stage-lago-secret"

    with pytest.raises(ConfigurationError):
        AdminConfig.from_env(env_override="dev", load_dotenv_file=False)


def test_zuplo_bucket_auto_resolution_prod_and_staging() -> None:
    backend = FakeBackend()
    prod_svc = backend.make_service(environment="production")
    assert prod_svc.zuplo.resolve_bucket() == "dev-portal-with-api-keys-production"

    stage_svc = backend.make_service(environment="staging")
    assert stage_svc.zuplo.resolve_bucket() == "dev-portal-with-api-keys-staging"


def test_zuplo_bucket_ambiguous_raises_helpful_error() -> None:
    backend = FakeBackend()
    backend.buckets = [
        {"id": "bckt_1", "name": "dev-portal-with-api-keys-prod-a", "description": ""},
        {"id": "bckt_2", "name": "dev-portal-with-api-keys-prod-b", "description": ""},
    ]
    svc = backend.make_service(environment="production")
    with pytest.raises(ZuploError, match="ZUPLO_BUCKET_NAME"):
        svc.zuplo.resolve_bucket()


def test_lookup_partial_email_joins_lago_and_zuplo() -> None:
    backend = FakeBackend(wallet_name="perpaid_credits")
    svc = backend.make_service()

    results = svc.lookup_users("strawbsai", include_transactions=True)
    assert len(results) == 2

    test23 = next(u for u in results if u.user_id == USER_UUID)
    assert test23.email == "test23@strawbsai.com"
    assert test23.lago is not None
    assert test23.lago.prepaid_wallet is not None
    assert test23.lago.prepaid_wallet.name == "perpaid_credits"
    assert test23.lago.prepaid_wallet.credits_ongoing_balance == 12.50
    assert len(test23.lago.prepaid_wallet.recent_transactions) == 1
    assert test23.zuplo is not None
    assert test23.zuplo.plan == "free"
    assert test23.zuplo.rate_limit is not None
    assert test23.zuplo.rate_limit.requests_per_window == 100


def test_gift_credits_dry_run_then_confirmed_and_verified() -> None:
    backend = FakeBackend()
    svc = backend.make_service()

    # Dry run does not mutate wallet
    preview = svc.gift_credits("test23@strawbsai.com", 100, reason="Partner grant", confirm=False)
    assert preview.dry_run is True
    assert preview.balance_before == 12.50
    assert preview.balance_after == 12.50
    assert preview.expected_balance_after == 112.50
    assert backend.wallet_balance == 12.50

    # Confirmed executes and re-fetches Lago wallet to verify
    result = svc.gift_credits("test23@strawbsai.com", 100, reason="Partner grant", confirm=True)
    assert result.dry_run is False
    assert result.verified is True
    assert result.balance_before == 12.50
    assert result.balance_after == 112.50
    assert result.transaction_id == "tx-gift-2"
    assert backend.wallet_balance == 112.50


def test_gift_credits_enforces_safety_limit_and_ambiguity() -> None:
    backend = FakeBackend()
    svc = backend.make_service(max_gift_usd=250.0)

    with pytest.raises(SafetyLimitError, match="PUBLICAI_MAX_GIFT_USD"):
        svc.gift_credits("test23@strawbsai.com", 300, confirm=True)

    with pytest.raises(SafetyLimitError, match="greater than"):
        svc.gift_credits("test23@strawbsai.com", -5, confirm=True)

    with pytest.raises(AmbiguousUserError):
        svc.gift_credits("strawbsai", 10, confirm=False)

    with pytest.raises(UserNotFoundError):
        svc.gift_credits("nobody@example.com", 10, confirm=False)


def test_set_user_tier_preserves_other_metadata_and_verifies() -> None:
    backend = FakeBackend()
    svc = backend.make_service()

    preview = svc.set_user_tier("test23@strawbsai.com", "enterprise", confirm=False)
    assert preview.dry_run is True
    assert preview.previous_plan == "free"
    assert preview.new_plan == "enterprise"
    assert preview.new_rate_limit.requests_per_window == 10000
    assert backend.consumers[USER_UUID]["metadata"]["plan"] == "free"

    result = svc.set_user_tier("test23@strawbsai.com", "enterprise", confirm=True)
    assert result.dry_run is False
    assert result.verified is True
    assert result.metadata_after == {"plan": "enterprise", "org": "strawbs"}
    assert backend.consumers[USER_UUID]["metadata"] == {"plan": "enterprise", "org": "strawbs"}


def test_cli_tiers_and_status(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("LAGO_API_KEY", raising=False)
    monkeypatch.delenv("ZUPLO_API_KEY", raising=False)
    monkeypatch.delenv("PUBLICAI_ADMIN_ENV", raising=False)

    assert cli_main(["--json", "tiers"]) == 0
    tiers = json.loads(capsys.readouterr().out)
    assert [t["tier"] for t in tiers] == ["free", "plus", "pro", "enterprise"]

    assert cli_main(["--staging", "--json", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["environment"] == "staging"
    assert status["lago_api_url"] == LAGO_STAGING_API_URL


@pytest.mark.asyncio
async def test_mcp_server_registers_expected_tools() -> None:
    tools = await mcp_server.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "get_environment_status",
        "list_plan_tiers",
        "list_zuplo_buckets",
        "lookup_user",
        "gift_credits",
        "set_user_tier",
    }
