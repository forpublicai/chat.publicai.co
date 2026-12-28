from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
import sys
import unittest

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import main as hc_main  # noqa: E402
import platform_e2e as e2e  # noqa: E402


class PlatformE2EUnitTests(unittest.TestCase):
    def test_synthetic_email_generation_and_safety_guard(self):
        email, tag = e2e.build_synthetic_email("publicaitests@agentmail.to")
        self.assertEqual(len(tag), 12)
        self.assertEqual(email, f"publicaitests+{tag}@agentmail.to")
        self.assertTrue(e2e.is_safe_synthetic_email(email, "publicaitests@agentmail.to"))

        # Must reject base inbox without +tag, other users, or other domains
        self.assertFalse(e2e.is_safe_synthetic_email("publicaitests@agentmail.to", "publicaitests@agentmail.to"))
        self.assertFalse(e2e.is_safe_synthetic_email("test23@strawbsai.com", "publicaitests@agentmail.to"))
        self.assertFalse(e2e.is_safe_synthetic_email("publicaitests+short@agentmail.to", "publicaitests@agentmail.to"))
        self.assertFalse(e2e.is_safe_synthetic_email("publicaitests+68z7a45d63r7@evil.com", "publicaitests@agentmail.to"))

    def test_sanitize_error_message_redacts_secrets(self):
        pw = "PubAiE2e!deadbeef123456789Z&"
        raw = (
            f"Failed with key zpka_abcdef1234567890_xyz and Bearer secret_tok_999 "
            f"pw={pw} url=https://login.publicai.co/u/email-verification?ticket=supersecretticket123#"
        )
        cleaned = e2e.sanitize_error_message(raw, extra_secrets=[pw])
        self.assertNotIn("zpka_abcdef1234567890_xyz", cleaned)
        self.assertNotIn("secret_tok_999", cleaned)
        self.assertNotIn(pw, cleaned)
        self.assertNotIn("supersecretticket123", cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_extract_verification_url_unescapes_html(self):
        html_body = (
            '<p>Welcome!</p><a href="https://login.publicai.co/u/email-verification'
            '?ticket=abc123XYZ&amp;client_id=GsHp">Verify your account</a>'
        )
        url = e2e.extract_verification_url("", html_body, auth0_domain="login.publicai.co")
        self.assertEqual(
            url,
            "https://login.publicai.co/u/email-verification?ticket=abc123XYZ&client_id=GsHp",
        )

        # Reject third-party phishing/spam links even if they embed login.publicai.co in query/path
        phish = (
            '<a href="https://evil.com/verify?next=login.publicai.co&amp;ticket=abc">Verify</a>'
            '<a href="http://login.publicai.co/u/email-verification?ticket=insecure">HTTP</a>'
            '<a href="https://login.publicai.co.evil.com/u/email-verification?ticket=sub">Sub</a>'
        )
        self.assertIsNone(e2e.extract_verification_url("", phish, auth0_domain="login.publicai.co"))

    def test_poll_agentmail_ignores_random_emails_to_base_inbox(self):
        now = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
        target = "publicaitests+68z7a45d63r7@agentmail.to"
        fetched_details: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/messages"):
                return httpx.Response(
                    200,
                    json={
                        "count": 2,
                        "messages": [
                            {
                                "message_id": "msg_random_spam",
                                "to": ["publicaitests@agentmail.to"],
                                "subject": "Verify your Public AI account",
                                "timestamp": "2026-12-07T10:00:05Z",
                            },
                            {
                                "message_id": "msg_other_tag",
                                "to": ["publicaitests+aaaaaaaaaaaa@agentmail.to"],
                                "subject": "Verify your email",
                                "timestamp": "2026-12-07T10:00:06Z",
                            },
                        ],
                    },
                )
            fetched_details.append(request.url.path)
            return httpx.Response(404)

        cfg = e2e.E2EConfig(
            inbox_email="publicaitests@agentmail.to",
            agentmail_api_key="am_test_secret_12345",
            email_poll_timeout_seconds=0.15,
            email_poll_interval_seconds=0.05,
        )
        artifacts = e2e.RunArtifacts()
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(TimeoutError):
                e2e.poll_agentmail_for_verification_url(
                    client,
                    cfg,
                    target_email=target,
                    random_tag="68z7a45d63r7",
                    not_before=now,
                    artifacts=artifacts,
                )
        # Random emails to base inbox or other tags must NEVER even be fetched or deleted
        self.assertEqual(fetched_details, [])
        self.assertEqual(artifacts.agentmail_message_ids, [])

    def test_extract_api_key_artifacts_from_zuplo_consumer_payload(self):
        payload = {
            "id": "csmr_123",
            "name": "3f2428ef-d2ec-460b-b5d3-eaf027432ce0",
            "tags": {
                "sub": "auth0|67890abcdef",
                "email": "publicaitests+68z7a45d63r7@agentmail.to",
            },
            "apiKeys": {
                "data": [
                    {
                        "id": "key_1",
                        "key": "zpka_1234567890abcdef_testkey",
                    }
                ]
            },
        }
        key, uuid_val, sub_val = e2e.extract_api_key_artifacts(payload)
        self.assertEqual(key, "zpka_1234567890abcdef_testkey")
        self.assertEqual(uuid_val, "3f2428ef-d2ec-460b-b5d3-eaf027432ce0")
        self.assertEqual(sub_val, "auth0|67890abcdef")

    def test_poll_agentmail_matches_exact_plus_tag(self):
        now = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
        target = "publicaitests+68z7a45d63r7@agentmail.to"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/messages"):
                self.assertEqual(request.url.params.get("include_spam"), "true")
                return httpx.Response(
                    200,
                    json={
                        "count": 2,
                        "messages": [
                            {
                                "message_id": "msg_other",
                                "to": ["publicaitests+other1111111@agentmail.to"],
                                "subject": "Verify your email",
                                "timestamp": "2026-12-07T10:00:05Z",
                            },
                            {
                                "message_id": "msg_target",
                                "to": [f"Public AI <{target}>"],
                                "subject": "Verify your email",
                                "labels": ["spam"],
                                "timestamp": "2026-12-07T10:00:10Z",
                            },
                        ],
                    },
                )
            if request.url.path.endswith("/messages/msg_target"):
                return httpx.Response(
                    200,
                    json={
                        "message_id": "msg_target",
                        "to": [target],
                        "html": '<a href="https://login.publicai.co/u/email-verification?ticket=tok999">Verify</a>',
                    },
                )
            return httpx.Response(404)

        cfg = e2e.E2EConfig(
            inbox_email="publicaitests@agentmail.to",
            agentmail_api_key="am_test_secret_12345",
            email_poll_timeout_seconds=5.0,
            email_poll_interval_seconds=0.05,
        )
        artifacts = e2e.RunArtifacts()
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            url = e2e.poll_agentmail_for_verification_url(
                client,
                cfg,
                target_email=target,
                random_tag="68z7a45d63r7",
                not_before=now,
                artifacts=artifacts,
            )
        self.assertEqual(url, "https://login.publicai.co/u/email-verification?ticket=tok999")
        self.assertEqual(artifacts.agentmail_message_ids, ["msg_target"])

    def test_cleanup_single_account_deletes_lago_zuplo_auth0_and_stripe(self):
        target = "publicaitests+68z7a45d63r7@agentmail.to"
        uuid_val = "3f2428ef-d2ec-460b-b5d3-eaf027432ce0"
        calls: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("utf-8").split("?", 1)[0]
            calls.append((request.method, f"{request.url.host}{raw_path}"))
            if request.method == "GET" and request.url.path.endswith("/consumers"):
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "name": uuid_val,
                                "tags": {"sub": "auth0|user99", "email": target},
                            }
                        ]
                    },
                )
            if request.method == "GET" and request.url.path == "/api/v1/customers":
                return httpx.Response(200, json={"customers": []})
            if request.method == "GET" and request.url.path == f"/api/v1/customers/{uuid_val}":
                return httpx.Response(
                    200,
                    json={
                        "customer": {
                            "external_id": uuid_val,
                            "email": target,
                            "billing_configuration": {"provider_customer_id": "cus_stripe123"},
                        }
                    },
                )
            if request.method == "DELETE" and request.url.path == f"/api/v1/subscriptions/{uuid_val}":
                self.assertEqual(request.url.params.get("on_termination_invoice"), "skip")
                return httpx.Response(200, json={})
            if request.method == "DELETE" and request.url.path == f"/api/v1/customers/{uuid_val}":
                return httpx.Response(200, json={})
            if request.method == "DELETE" and request.url.path.endswith(f"/consumers/{uuid_val}"):
                return httpx.Response(204)
            if request.method == "POST" and request.url.path == "/oauth/token":
                return httpx.Response(200, json={"access_token": "mgmt_tok"})
            if request.method == "DELETE" and "/api/v2/users/" in request.url.path:
                return httpx.Response(204)
            if request.method == "GET" and request.url.path == "/v1/customers/cus_stripe123":
                return httpx.Response(200, json={"id": "cus_stripe123", "email": target})
            if request.method == "DELETE" and request.url.path == "/v1/customers/cus_stripe123":
                return httpx.Response(200, json={"deleted": True})
            return httpx.Response(404)

        cfg = e2e.E2EConfig(
            inbox_email="publicaitests@agentmail.to",
            lago_api_key="lago_secret",
            zuplo_api_key="zp_secret",
            zuplo_bucket_name="bckt_prod",
            auth0_mgmt_client_id="cid",
            auth0_mgmt_client_secret="csec",
            stripe_api_key="rk_live_secret",
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            errs = e2e.cleanup_single_account(client, cfg, target_email=target)
        self.assertEqual(errs, [])
        self.assertIn(("DELETE", f"lago-api.publicai.co/api/v1/subscriptions/{uuid_val}"), calls)
        self.assertIn(("DELETE", f"lago-api.publicai.co/api/v1/customers/{uuid_val}"), calls)
        self.assertIn(
            ("DELETE", f"dev.zuplo.com/v1/accounts/maroon_confused_gopher/key-buckets/bckt_prod/consumers/{uuid_val}"),
            calls,
        )
        self.assertIn(("DELETE", "login.publicai.co/api/v2/users/auth0%7Cuser99"), calls)
        self.assertIn(("DELETE", "api.stripe.com/v1/customers/cus_stripe123"), calls)

    def test_cleanup_single_account_uses_canonical_auth0_mgmt_domain_and_reports_lookup_errors(self):
        target = "publicaitests+68z7a45d63r7@agentmail.to"
        token_payloads: list[dict] = []
        calls: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("utf-8").split("?", 1)[0]
            calls.append((request.method, f"{request.url.host}{raw_path}"))
            if request.method == "GET" and request.url.path.endswith("/consumers"):
                return httpx.Response(200, json={"data": []})
            if request.method == "GET" and request.url.path == "/api/v1/customers":
                return httpx.Response(200, json={"customers": []})
            if request.method == "POST" and request.url.path == "/oauth/token":
                token_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"access_token": "mgmt_tok"})
            if request.method == "GET" and request.url.path == "/api/v2/users-by-email":
                self.assertEqual(request.url.params.get("email"), target)
                return httpx.Response(
                    200,
                    json=[{"user_id": "auth0|earlyabort1", "email": target}],
                )
            if request.method == "DELETE" and request.url.path == "/api/v2/users/auth0%7Cearlyabort1":
                return httpx.Response(204)
            return httpx.Response(404)

        cfg = e2e.E2EConfig(
            inbox_email="publicaitests@agentmail.to",
            lago_api_key="lago_secret",
            zuplo_api_key="zp_secret",
            zuplo_bucket_name="bckt_prod",
            auth0_domain="login.publicai.co",
            auth0_mgmt_domain="dev-jyeiymyqbfr1xz21.us.auth0.com",
            auth0_mgmt_client_id="cid",
            auth0_mgmt_client_secret="csec",
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            errs = e2e.cleanup_single_account(client, cfg, target_email=target)

        self.assertEqual(errs, [])
        self.assertEqual(len(token_payloads), 1)
        self.assertEqual(
            token_payloads[0]["audience"],
            "https://dev-jyeiymyqbfr1xz21.us.auth0.com/api/v2/",
        )
        self.assertIn(("POST", "dev-jyeiymyqbfr1xz21.us.auth0.com/oauth/token"), calls)
        self.assertIn(("GET", "dev-jyeiymyqbfr1xz21.us.auth0.com/api/v2/users-by-email"), calls)
        self.assertIn(
            ("DELETE", "dev-jyeiymyqbfr1xz21.us.auth0.com/api/v2/users/auth0%7Cearlyabort1"),
            calls,
        )

        # Also verify non-200 users-by-email response is reported instead of silently skipped
        def forbidden_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/consumers"):
                return httpx.Response(200, json={"data": []})
            if request.method == "GET" and request.url.path == "/api/v1/customers":
                return httpx.Response(200, json={"customers": []})
            if request.method == "POST" and request.url.path == "/oauth/token":
                return httpx.Response(200, json={"access_token": "mgmt_tok"})
            if request.method == "GET" and request.url.path == "/api/v2/users-by-email":
                return httpx.Response(403, text="Insufficient scope: read:users")
            return httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(forbidden_handler)) as client:
            errs_403 = e2e.cleanup_single_account(client, cfg, target_email=target)
        self.assertEqual(len(errs_403), 1)
        self.assertIn("Auth0 user lookup HTTP 403", errs_403[0])

    def test_sweep_orphaned_synthetic_accounts_cleans_old_auth0_users_only(self):
        deleted_paths: list[str] = []
        search_params: list[dict[str, str]] = []
        recent_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("utf-8").split("?", 1)[0]
            if request.method == "POST" and request.url.path == "/oauth/token":
                self.assertEqual(request.url.host, "dev-jyeiymyqbfr1xz21.us.auth0.com")
                return httpx.Response(200, json={"access_token": "mgmt_tok"})
            if request.method == "GET" and request.url.path == "/api/v2/users":
                self.assertEqual(request.url.host, "dev-jyeiymyqbfr1xz21.us.auth0.com")
                search_params.append(dict(request.url.params))
                return httpx.Response(
                    200,
                    json=[
                        {
                            "user_id": "auth0|old_orphan",
                            "email": "publicaitests+abcdef123456@agentmail.to",
                            "created_at": "2026-12-10T00:00:00.000Z",
                        },
                        {
                            "user_id": "auth0|fresh_inflight",
                            "email": "publicaitests+fedcba654321@agentmail.to",
                            "created_at": recent_iso,
                        },
                        {
                            "user_id": "auth0|base_inbox",
                            "email": "publicaitests@agentmail.to",
                            "created_at": "2026-12-01T00:00:00.000Z",
                        },
                        {
                            "user_id": "auth0|other_domain",
                            "email": "publicaitests+abcdef123456@example.com",
                            "created_at": "2026-12-01T00:00:00.000Z",
                        },
                    ],
                )
            if request.method == "DELETE" and request.url.path.startswith("/api/v2/users/"):
                deleted_paths.append(f"{request.url.host}{raw_path}")
                return httpx.Response(204)
            return httpx.Response(404)

        cfg = e2e.E2EConfig(
            inbox_email="publicaitests@agentmail.to",
            auth0_domain="login.publicai.co",
            auth0_mgmt_domain="dev-jyeiymyqbfr1xz21.us.auth0.com",
            auth0_mgmt_client_id="cid",
            auth0_mgmt_client_secret="csec",
            orphan_sweep_hours=2.0,
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            e2e.sweep_orphaned_synthetic_accounts(client, cfg)

        self.assertEqual(len(search_params), 1)
        self.assertEqual(search_params[0]["q"], "email:publicaitests*")
        self.assertEqual(search_params[0]["search_engine"], "v3")
        self.assertEqual(
            deleted_paths,
            ["dev-jyeiymyqbfr1xz21.us.auth0.com/api/v2/users/auth0%7Cold_orphan"],
        )

    def test_main_failure_streaks_ignore_skipped_steps(self):
        hc_main.failure_streaks["platform_e2e"] = {}
        run1 = [
            {"step": "docs_load", "model": "docs_load", "success": True, "skipped": False, "duration_seconds": 1.1},
            {"step": "auth0_signup", "model": "auth0_signup", "success": False, "skipped": False, "duration_seconds": 4.2, "error": "Auth0 500"},
            {"step": "wallet_balance_2usd", "model": "wallet_balance_2usd", "success": False, "skipped": True, "duration_seconds": 0.0, "error": "Skipped"},
        ]
        hc_main.update_failure_streaks("platform_e2e", run1, 1700000000.0)
        self.assertEqual(hc_main.failure_streaks["platform_e2e"]["auth0_signup"]["consecutive_failures"], 1)
        self.assertNotIn("wallet_balance_2usd", hc_main.failure_streaks["platform_e2e"])

        formatted = hc_main.format_layer_results(
            "platform_e2e",
            run1,
            1700000000.0,
            "auth0_signup: Auth0 500",
            3600.0,
            extra_fields={"total_duration_seconds": 5.3},
        )
        self.assertIsNone(formatted["check_error"])
        self.assertEqual(formatted["total_duration_seconds"], 5.3)
        by_step = {r["step"]: r for r in formatted["results"]}
        self.assertEqual(by_step["auth0_signup"]["consecutive_failures"], 1)
        self.assertTrue(by_step["wallet_balance_2usd"]["skipped"])
        self.assertEqual(by_step["wallet_balance_2usd"]["consecutive_failures"], 0)

    def test_extract_wallet_ui_balance_ignores_total_credits_when_primary_is_zero(self):
        # Reproduces the 2026-12-11T11:26:30Z race where Lago reported credits_balance=2.00
        # ("Total credits: $2.00") while credits_ongoing_balance was still 0.00 ("$0.00 USD").
        transient_zero_page = (
            "Billing\nWallet Balance\nView billing portal\n"
            "$0.00\nUSD\n"
            "Total credits:\n$2.00\n"
            "Current billing period usage:\n-$0.00\n"
            "Remaining balance:\n$0.00\n"
            "Add Payment Method"
        )
        self.assertEqual(e2e.extract_wallet_ui_balance_usd(transient_zero_page), 0.0)

        settled_page = (
            "Billing\nWallet Balance\nView billing portal\n"
            "$2.00\nUSD\n"
            "Total credits:\n$2.00\n"
            "Current billing period usage:\n-$0.00\n"
            "Remaining balance:\n$2.00\n"
        )
        self.assertEqual(e2e.extract_wallet_ui_balance_usd(settled_page), 2.0)

        self.assertIsNone(e2e.extract_wallet_ui_balance_usd("Billing\nLoading your balance...\n$2.00 USD"))
        self.assertEqual(e2e.extract_wallet_ui_balance_usd("Total credits: $5.00\nRemaining balance: $2.00"), 2.0)

    def test_extract_wallet_api_balance_usd(self):
        bal, detail = e2e.extract_wallet_api_balance_usd(
            {"wallets": [{"credits_ongoing_balance": "0.00", "credits_balance": "2.00"}]}
        )
        self.assertEqual(bal, 0.0)
        self.assertIn("credits_ongoing_balance='0.00'", detail)
        self.assertIn("credits_balance='2.00'", detail)

        bal, _ = e2e.extract_wallet_api_balance_usd(
            {"wallets": [{"credits_ongoing_balance": "2.00", "credits_balance": "2.00"}]}
        )
        self.assertEqual(bal, 2.0)

        bal, _ = e2e.extract_wallet_api_balance_usd({"wallets": [{"credits_balance": "2.00"}]})
        self.assertEqual(bal, 2.0)

        bal, detail = e2e.extract_wallet_api_balance_usd({"wallets": []})
        self.assertIsNone(bal)
        self.assertIn("empty wallets array", detail)

    def test_wait_for_wallet_balance_reloads_after_transient_zero(self):
        snapshots: list[dict] = [
            {"wallets": [{"credits_ongoing_balance": "0.00", "credits_balance": "2.00"}]}
        ]

        class _FakePage:
            def __init__(self) -> None:
                self.reloads = 0

            async def inner_text(self, selector: str) -> str:
                if self.reloads == 0:
                    return (
                        "Billing\nWallet Balance\n$0.00\nUSD\n"
                        "Total credits:\n$2.00\nRemaining balance:\n$0.00"
                    )
                return (
                    "Billing\nWallet Balance\n$2.00\nUSD\n"
                    "Total credits:\n$2.00\nRemaining balance:\n$2.00"
                )

            async def wait_for_timeout(self, ms: int) -> None:
                await asyncio.sleep(ms / 1000.0)

            async def reload(self, **kwargs) -> None:
                self.reloads += 1
                snapshots.append(
                    {"wallets": [{"credits_ongoing_balance": "2.00", "credits_balance": "2.00"}]}
                )

        page = _FakePage()
        ui_bal, api_bal, reloads = asyncio.run(
            e2e.wait_for_wallet_balance(
                page,
                snapshots,
                expected_balance_usd=2.0,
                timeout_seconds=1.5,
                poll_interval_ms=10,
                reload_backoff_seconds=0.02,
                min_reload_remaining_seconds=0.05,
            )
        )
        self.assertEqual(ui_bal, 2.0)
        self.assertEqual(api_bal, 2.0)
        self.assertEqual(reloads, 1)
        self.assertEqual(page.reloads, 1)

    def test_wait_for_wallet_balance_succeeds_without_reload_when_healthy(self):
        snapshots: list[dict] = [
            {"wallets": [{"credits_ongoing_balance": "2.00", "credits_balance": "2.00"}]}
        ]

        class _HealthyPage:
            def __init__(self) -> None:
                self.reloads = 0

            async def inner_text(self, selector: str) -> str:
                return "Billing\nWallet Balance\n$2.00\nUSD\nTotal credits:\n$2.00"

            async def wait_for_timeout(self, ms: int) -> None:
                await asyncio.sleep(ms / 1000.0)

            async def reload(self, **kwargs) -> None:
                self.reloads += 1

        page = _HealthyPage()
        ui_bal, api_bal, reloads = asyncio.run(
            e2e.wait_for_wallet_balance(
                page,
                snapshots,
                expected_balance_usd=2.0,
                timeout_seconds=1.0,
                poll_interval_ms=10,
                reload_backoff_seconds=0.02,
            )
        )
        self.assertEqual((ui_bal, api_bal, reloads), (2.0, 2.0, 0))
        self.assertEqual(page.reloads, 0)

    def test_wait_for_wallet_balance_raises_clear_error_when_stuck_at_zero(self):
        snapshots: list[dict] = [
            {"wallets": [{"credits_ongoing_balance": "0.00", "credits_balance": "2.00"}]}
        ]

        class _StuckZeroPage:
            def __init__(self) -> None:
                self.reloads = 0

            async def inner_text(self, selector: str) -> str:
                return "Billing\nWallet Balance\n$0.00\nUSD\nTotal credits:\n$2.00"

            async def wait_for_timeout(self, ms: int) -> None:
                await asyncio.sleep(ms / 1000.0)

            async def reload(self, **kwargs) -> None:
                self.reloads += 1
                snapshots.append(
                    {"wallets": [{"credits_ongoing_balance": "0.00", "credits_balance": "2.00"}]}
                )

        page = _StuckZeroPage()
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(
                e2e.wait_for_wallet_balance(
                    page,
                    snapshots,
                    expected_balance_usd=2.0,
                    timeout_seconds=0.18,
                    poll_interval_ms=10,
                    reload_backoff_seconds=0.03,
                    min_reload_remaining_seconds=0.03,
                )
            )
        self.assertGreaterEqual(page.reloads, 1)
        msg = str(ctx.exception)
        self.assertIn("credits_ongoing_balance=0.00 USD != expected 2.00 USD", msg)
        self.assertIn("ui_balance=$0.00", msg)
        self.assertIn("reloads=", msg)

    def test_select_chat_models_ordering_filtering_and_deduplication(self):
        listed = [
            "org/text-embed-v1",
            "BSC-LT/ALIA-40b-instruct",
            "org/whisper-large",
            "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            "swiss-ai/apertus-v1.5-70b",
            "BSC-LT/ALIA-40b-instruct",
            "org/rerank-v2",
        ]
        # Preferred model listed -> goes first, followed by remaining chat-capable models in list order
        self.assertEqual(
            e2e.select_chat_models(listed, "swiss-ai/apertus-v1.5-70b"),
            [
                "swiss-ai/apertus-v1.5-70b",
                "BSC-LT/ALIA-40b-instruct",
                "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            ],
        )
        self.assertEqual(
            e2e.select_chat_model(listed, "swiss-ai/apertus-v1.5-70b"),
            "swiss-ai/apertus-v1.5-70b",
        )

        # Preferred model NOT listed (prod swiss-ai/apertus-v1.5-8b case) -> unlisted preferred is omitted
        self.assertEqual(
            e2e.select_chat_models(listed, "swiss-ai/apertus-v1.5-8b"),
            [
                "BSC-LT/ALIA-40b-instruct",
                "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                "swiss-ai/apertus-v1.5-70b",
            ],
        )

        # Only non-chat models listed -> falls back to all listed models in order
        self.assertEqual(
            e2e.select_chat_models(["org/embed-1", "org/audio-2"], "missing/model"),
            ["org/embed-1", "org/audio-2"],
        )

        with self.assertRaises(ValueError):
            e2e.select_chat_models([], "swiss-ai/apertus-v1.5-8b")

    def test_run_chat_completion_with_fallback_recovers_in_order_when_preferred_unlisted(self):
        # Reproduces the prod outage where preferred swiss-ai/apertus-v1.5-8b is unlisted,
        # BSC-LT/ALIA-40b-instruct returns HTTP 403 (inactive nextbit256 key), and the next model works.
        seen_requests: list[tuple[str, bool]] = []
        secret_key = "zpka_live_secret_token_99999"

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            model_id = body["model"]
            seen_requests.append((model_id, bool(body.get("stream"))))
            if model_id == "BSC-LT/ALIA-40b-instruct":
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "message": f"Invalid or inactive API key (leaked {secret_key})",
                            "type": "authentication_error",
                        }
                    },
                )
            if model_id == "aisingapore/Gemma-SEA-LION-v4-27B-IT":
                sse = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
                return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            return httpx.Response(500, text="should not be reached")

        models = [
            "BSC-LT/ALIA-40b-instruct",
            "org/text-embed-001",
            "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            "swiss-ai/apertus-v1.5-70b",
        ]
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            outcome = e2e.run_chat_completion_with_fallback(
                client,
                "https://api.publicai.co",
                secret_key,
                models,
                preferred_model="swiss-ai/apertus-v1.5-8b",
                per_model_timeout_seconds=10.0,
                total_timeout_seconds=60.0,
                extra_secrets=[secret_key],
            )

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.served_model, "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertIsNotNone(outcome.ttft)
        self.assertIsNone(outcome.error)
        # HTTP 403 must NOT trigger a redundant non-streaming retry; 3rd chat model must NOT be called
        self.assertEqual(
            seen_requests,
            [
                ("BSC-LT/ALIA-40b-instruct", True),
                ("aisingapore/Gemma-SEA-LION-v4-27B-IT", True),
            ],
        )
        self.assertEqual(len(outcome.attempts), 2)
        self.assertEqual(outcome.attempts[0]["model"], "BSC-LT/ALIA-40b-instruct")
        self.assertFalse(outcome.attempts[0]["success"])
        self.assertIn("HTTP Error 403", outcome.attempts[0]["error"])
        self.assertIn("Invalid or inactive API key", outcome.attempts[0]["error"])
        self.assertNotIn(secret_key, outcome.attempts[0]["error"])
        self.assertEqual(outcome.attempts[1]["model"], "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertTrue(outcome.attempts[1]["success"])
        self.assertIsNone(outcome.attempts[1]["error"])

    def test_run_chat_completion_with_fallback_tries_preferred_first_then_remaining_in_order(self):
        seen_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            model_id = body["model"]
            seen_models.append(model_id)
            if model_id == "swiss-ai/apertus-v1.5-70b":
                return httpx.Response(503, text="upstream overloaded")
            if model_id == "BSC-LT/ALIA-40b-instruct":
                return httpx.Response(403, text="Invalid or inactive API key")
            sse = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        models = [
            "BSC-LT/ALIA-40b-instruct",
            "org/rerank-v1",
            "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            "swiss-ai/apertus-v1.5-70b",
        ]
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            outcome = e2e.run_chat_completion_with_fallback(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                models,
                preferred_model="swiss-ai/apertus-v1.5-70b",
                per_model_timeout_seconds=10.0,
                total_timeout_seconds=60.0,
            )

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.served_model, "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertEqual(
            seen_models,
            [
                "swiss-ai/apertus-v1.5-70b",
                "BSC-LT/ALIA-40b-instruct",
                "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            ],
        )
        self.assertEqual([a["model"] for a in outcome.attempts], seen_models)
        self.assertEqual([a["success"] for a in outcome.attempts], [False, False, True])

    def test_run_chat_completion_with_fallback_all_models_fail_reports_no_served_model(self):
        seen_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            model_id = body["model"]
            seen_models.append(model_id)
            if model_id == "m/preferred":
                return httpx.Response(403, text="Invalid or inactive API key")
            if model_id == "m/second":
                raise httpx.ReadTimeout("timed out reading response")
            if model_id == "m/third":
                return httpx.Response(502, text="Bad Gateway")
            return httpx.Response(500, text="unexpected")

        models = ["m/second", "m/embed-skip", "m/preferred", "m/third"]
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            outcome = e2e.run_chat_completion_with_fallback(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                models,
                preferred_model="m/preferred",
                per_model_timeout_seconds=5.0,
                total_timeout_seconds=60.0,
            )

        self.assertFalse(outcome.success)
        self.assertIsNone(outcome.served_model)
        self.assertIsNone(outcome.ttft)
        self.assertEqual(seen_models, ["m/preferred", "m/second", "m/third"])
        self.assertEqual(len(outcome.attempts), 3)
        self.assertTrue(all(not a["success"] for a in outcome.attempts))
        self.assertIn("HTTP Error 403", outcome.attempts[0]["error"])
        self.assertIn("Timed out", outcome.attempts[1]["error"])
        self.assertIn("HTTP Error 502", outcome.attempts[2]["error"])
        self.assertIsNotNone(outcome.error)
        self.assertIn("All 3 eligible chat models failed", outcome.error)
        self.assertIn("m/preferred", outcome.error)
        self.assertIn("m/second", outcome.error)
        self.assertIn("m/third", outcome.error)

    def test_call_chat_completion_non_stream_fallback_policy_and_timeout(self):
        # 1. HTTP 400 (stream unsupported) falls back once to non-streaming within the same budget
        stream_flags_400: list[bool] = []

        def handler_400(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            stream_flags_400.append(bool(body.get("stream")))
            if body.get("stream"):
                return httpx.Response(400, text="streaming not supported for this model")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "hello"}}]},
            )

        with httpx.Client(transport=httpx.MockTransport(handler_400)) as client:
            latency = e2e.call_chat_completion(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                "m/non-stream",
                timeout_seconds=5.0,
            )
        self.assertGreaterEqual(latency, 0.0)
        self.assertEqual(stream_flags_400, [True, False])

        # 2. HTTP 200 empty SSE stream falls back once to non-streaming
        stream_flags_empty: list[bool] = []

        def handler_empty_stream(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            stream_flags_empty.append(bool(body.get("stream")))
            if body.get("stream"):
                return httpx.Response(200, text="data: [DONE]\n\n")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "hello"}}]},
            )

        with httpx.Client(transport=httpx.MockTransport(handler_empty_stream)) as client:
            latency = e2e.call_chat_completion(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                "m/empty-sse",
                timeout_seconds=5.0,
            )
        self.assertGreaterEqual(latency, 0.0)
        self.assertEqual(stream_flags_empty, [True, False])

        # 3. Timeout fails immediately without sending a second non-streaming request
        timeout_calls: list[bool] = []

        def handler_timeout(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            timeout_calls.append(bool(body.get("stream")))
            raise httpx.ReadTimeout("stream timed out")

        with httpx.Client(transport=httpx.MockTransport(handler_timeout)) as client:
            with self.assertRaises(TimeoutError):
                e2e.call_chat_completion(
                    client,
                    "https://api.publicai.co",
                    "zpka_test_key_12345678",
                    "m/slow",
                    timeout_seconds=2.0,
                )
        self.assertEqual(timeout_calls, [True])

    def test_run_chat_completion_with_fallback_enforces_per_model_and_step_time_budget(self):
        recorded_timeouts: list[tuple[str, float]] = []

        def slow_failing_call(
            client: httpx.Client,
            api_url: str,
            api_key: str,
            model_id: str,
            *,
            timeout_seconds: float,
        ) -> float:
            recorded_timeouts.append((model_id, timeout_seconds))
            import time as _time

            _time.sleep(0.08)
            raise TimeoutError(f"Timed out after {timeout_seconds:.2f}s on {model_id}")

        with httpx.Client() as client:
            outcome = e2e.run_chat_completion_with_fallback(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                ["m/1", "m/2", "m/3", "m/4"],
                preferred_model="",
                per_model_timeout_seconds=0.10,
                total_timeout_seconds=0.18,
                call_fn=slow_failing_call,
            )

        self.assertFalse(outcome.success)
        self.assertIsNone(outcome.served_model)
        # Budget (~0.18s) should stop before attempting all 4 slow models
        self.assertLess(len(outcome.attempts), 4)
        self.assertGreaterEqual(len(outcome.attempts), 2)
        for _, to_val in recorded_timeouts:
            self.assertLessEqual(to_val, 0.10 + 1e-6)
        self.assertIn("untried after", outcome.error or "")

    def test_main_formats_and_logs_platform_e2e_chosen_model_and_attempts(self):
        hc_main.failure_streaks["platform_e2e"] = {}
        attempts = [
            {
                "model": "BSC-LT/ALIA-40b-instruct",
                "success": False,
                "ttft": None,
                "duration_seconds": 26.3,
                "error": "HTTP Error 403: Invalid or inactive API key",
            },
            {
                "model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                "success": True,
                "ttft": 2.75,
                "duration_seconds": 2.75,
                "error": None,
            },
        ]
        results = [
            {
                "step": "api_chat_completion",
                "model": "api_chat_completion",
                "success": True,
                "skipped": False,
                "ttft": 2.75,
                "duration_seconds": 29.05,
                "error": None,
                "chosen_model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                "attempted_models": attempts,
            }
        ]
        hc_main.update_failure_streaks("platform_e2e", results, 1700000000.0)
        formatted = hc_main.format_layer_results(
            "platform_e2e",
            results,
            1700000000.0,
            None,
            3600.0,
            extra_fields={
                "total_duration_seconds": 67.2,
                "core_success": True,
                "cleanup_success": True,
                "chosen_model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                "attempted_models": attempts,
            },
        )
        self.assertEqual(formatted["chosen_model"], "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertEqual(formatted["attempted_models"], attempts)
        step = formatted["results"][0]
        self.assertEqual(step["chosen_model"], "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertEqual(step["attempted_models"], attempts)

        with self.assertLogs("health-check", level="INFO") as logs:
            hc_main.log_check_results("platform-e2e", results, None, default_api_base="https://platform.publicai.co")
        self.assertTrue(
            any("WARNING" in line and "succeeded via fallback model aisingapore/Gemma-SEA-LION-v4-27B-IT" in line for line in logs.output)
        )
        self.assertFalse(any("ERROR" in line for line in logs.output))

    def test_run_chat_completion_with_fallback_preferred_succeeds_first_without_fallback(self):
        seen_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_models.append(body["model"])
            sse = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            outcome = e2e.run_chat_completion_with_fallback(
                client,
                "https://api.publicai.co",
                "zpka_test_key_12345678",
                ["BSC-LT/ALIA-40b-instruct", "swiss-ai/apertus-v1.5-70b"],
                preferred_model="swiss-ai/apertus-v1.5-70b",
                per_model_timeout_seconds=10.0,
                total_timeout_seconds=60.0,
            )

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.served_model, "swiss-ai/apertus-v1.5-70b")
        self.assertEqual(seen_models, ["swiss-ai/apertus-v1.5-70b"])
        self.assertEqual(len(outcome.attempts), 1)
        self.assertTrue(outcome.attempts[0]["success"])
        self.assertIsNone(outcome.attempts[0]["error"])

        # Direct first-attempt success must NOT emit a fallback WARNING log
        results = [
            {
                "step": "api_chat_completion",
                "model": "api_chat_completion",
                "success": True,
                "skipped": False,
                "ttft": outcome.ttft,
                "duration_seconds": 0.1,
                "error": None,
                "chosen_model": outcome.served_model,
                "attempted_models": outcome.attempts,
            }
        ]
        with self.assertLogs("health-check", level="INFO") as logs:
            hc_main.log_check_results("platform-e2e", results, None, default_api_base="https://platform.publicai.co")
        self.assertFalse(any("WARNING" in line for line in logs.output))
        self.assertFalse(any("ERROR" in line for line in logs.output))

    def test_e2e_config_reads_chat_timeout_env_vars(self):
        orig = {
            k: os.environ.get(k)
            for k in (
                "PLATFORM_E2E_TIMEOUT_SECONDS",
                "PLATFORM_E2E_CHAT_MODEL_TIMEOUT_SECONDS",
                "PLATFORM_E2E_CHAT_STEP_TIMEOUT_SECONDS",
            )
        }
        try:
            os.environ["PLATFORM_E2E_TIMEOUT_SECONDS"] = "420"
            os.environ["PLATFORM_E2E_CHAT_MODEL_TIMEOUT_SECONDS"] = "22"
            os.environ["PLATFORM_E2E_CHAT_STEP_TIMEOUT_SECONDS"] = "210"
            cfg = e2e.E2EConfig.from_env()
            self.assertEqual(cfg.pipeline_timeout_seconds, 420.0)
            self.assertEqual(cfg.chat_model_timeout_seconds, 22.0)
            self.assertEqual(cfg.chat_step_timeout_seconds, 210.0)
        finally:
            for k, v in orig.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_run_platform_e2e_check_stores_chosen_model_and_attempted_models(self):
        from unittest import mock

        payload = {
            "success": True,
            "core_success": True,
            "cleanup_success": True,
            "total_duration_seconds": 42.5,
            "chosen_model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            "attempted_models": [
                {
                    "model": "BSC-LT/ALIA-40b-instruct",
                    "success": False,
                    "ttft": None,
                    "duration_seconds": 26.1,
                    "error": "HTTP Error 403: Invalid or inactive API key",
                },
                {
                    "model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                    "success": True,
                    "ttft": 2.6,
                    "duration_seconds": 2.6,
                    "error": None,
                },
            ],
            "error": None,
            "results": [
                {
                    "step": "api_chat_completion",
                    "model": "api_chat_completion",
                    "success": True,
                    "skipped": False,
                    "ttft": 2.6,
                    "duration_seconds": 28.7,
                    "error": None,
                    "chosen_model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                    "attempted_models": [
                        {
                            "model": "BSC-LT/ALIA-40b-instruct",
                            "success": False,
                            "ttft": None,
                            "duration_seconds": 26.1,
                            "error": "HTTP Error 403: Invalid or inactive API key",
                        },
                        {
                            "model": "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                            "success": True,
                            "ttft": 2.6,
                            "duration_seconds": 2.6,
                            "error": None,
                        },
                    ],
                }
            ],
        }

        fake_proc = mock.MagicMock()
        fake_proc.communicate.return_value = (json.dumps(payload), "")
        with mock.patch.object(hc_main.subprocess, "Popen", return_value=fake_proc):
            hc_main.run_platform_e2e_check()

        self.assertEqual(hc_main.platform_e2e_chosen_model, "aisingapore/Gemma-SEA-LION-v4-27B-IT")
        self.assertEqual(len(hc_main.platform_e2e_attempted_models), 2)
        self.assertIsNone(hc_main.platform_e2e_last_error)


if __name__ == "__main__":
    unittest.main()
