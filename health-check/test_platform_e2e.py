from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import logging
import os
import pathlib
import sys
import unittest
from unittest import mock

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

    def test_select_chat_model_returns_preferred_when_present(self):
        models = [
            "BSC-LT/ALIA-40b-instruct",
            "swiss-ai/apertus-8b-instruct",
            "swiss-ai/apertus-v1.5-70b",
        ]
        self.assertEqual(
            e2e.select_chat_model(models, "swiss-ai/apertus-v1.5-70b"),
            "swiss-ai/apertus-v1.5-70b",
        )
        self.assertEqual(
            e2e.select_chat_model(models, "  swiss-ai/apertus-v1.5-70b  "),
            "swiss-ai/apertus-v1.5-70b",
        )

    def test_select_chat_model_fails_loudly_when_configured_model_absent(self):
        models = [
            "BSC-LT/ALIA-40b-instruct",
            "aisingapore/Gemma-SEA-LION-v4-27B-IT",
            "swiss-ai/apertus-8b-instruct",
            "swiss-ai/apertus-v1.5-70b",
        ]
        with self.assertRaises(ValueError) as ctx:
            e2e.select_chat_model(models, "swiss-ai/apertus-v1.5-8b")
        msg = str(ctx.exception)
        self.assertIn("swiss-ai/apertus-v1.5-8b", msg)
        self.assertIn("4 served", msg)
        self.assertIn("PLATFORM_E2E_TEST_MODEL", msg)
        self.assertIn("(+1 more)", msg)
        # Ensure error fits cleanly inside status page error truncation (240 chars)
        self.assertLessEqual(len(msg), 240)

    def test_select_chat_model_falls_back_only_when_preferred_unset(self):
        models = [
            "Cohere/Cohere-embed-multilingual-v3.0",
            "Cohere/rerank-v3.5",
            "swiss-ai/apertus-v1.5-70b",
        ]
        self.assertEqual(e2e.select_chat_model(models, ""), "swiss-ai/apertus-v1.5-70b")
        self.assertEqual(e2e.select_chat_model(models, "   "), "swiss-ai/apertus-v1.5-70b")
        self.assertEqual(e2e.select_chat_model(models, None), "swiss-ai/apertus-v1.5-70b")

        with self.assertRaises(ValueError):
            e2e.select_chat_model([], "swiss-ai/apertus-v1.5-70b")

    def test_e2e_config_default_and_model_overrides(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = e2e.E2EConfig.from_env()
            self.assertEqual(cfg.preferred_model, "swiss-ai/apertus-v1.5-70b")

        with mock.patch.dict(os.environ, {"PLATFORM_E2E_TEST_MODEL": "   "}, clear=True):
            cfg = e2e.E2EConfig.from_env()
            self.assertEqual(cfg.preferred_model, "swiss-ai/apertus-v1.5-70b")

        with mock.patch.dict(
            os.environ,
            {"PLATFORM_E2E_TEST_MODEL": "swiss-ai/apertus-8b-instruct"},
            clear=True,
        ):
            cfg_env = e2e.E2EConfig.from_env()
            self.assertEqual(cfg_env.preferred_model, "swiss-ai/apertus-8b-instruct")

            cfg_cli = e2e.E2EConfig.from_env(model_override="swiss-ai/apertus-v1.5-70b")
            self.assertEqual(cfg_cli.preferred_model, "swiss-ai/apertus-v1.5-70b")

    def test_main_exposes_platform_e2e_chosen_model_in_results_and_logs(self):
        hc_main.failure_streaks["platform_e2e"] = {}
        run_results = [
            {"step": "api_chat_completion", "model": "api_chat_completion", "success": True, "skipped": False, "duration_seconds": 1.2},
        ]
        formatted = hc_main.format_layer_results(
            "platform_e2e",
            run_results,
            1700000000.0,
            None,
            3600.0,
            extra_fields={"chosen_model": "swiss-ai/apertus-v1.5-70b"},
        )
        self.assertEqual(formatted["chosen_model"], "swiss-ai/apertus-v1.5-70b")

        records: list[logging.LogRecord] = []

        class _CaptureHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        capture = _CaptureHandler()
        hc_main.logger.addHandler(capture)
        try:
            with mock.patch.object(hc_main, "emit_otlp_check_trace"):
                hc_main.log_check_results(
                    "platform-e2e",
                    run_results,
                    None,
                    default_api_base="https://platform.publicai.co",
                    extra_summary={"chosen_model": "swiss-ai/apertus-v1.5-70b"},
                )
        finally:
            hc_main.logger.removeHandler(capture)

        self.assertTrue(records)
        payload = json.loads(hc_main.JsonFormatter().format(records[-1]))
        self.assertEqual(payload["type"], "platform-e2e")
        self.assertEqual(payload["chosen_model"], "swiss-ai/apertus-v1.5-70b")

    def test_model_code_check_validates_platform_e2e_test_model(self):
        checker_path = pathlib.Path(__file__).resolve().parent / "model-code-check.py"
        spec = importlib.util.spec_from_file_location("model_code_check_e2e", checker_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        def _make_checker():
            checker = mod.ModelCodeChecker()
            checker.active_models = [
                {
                    "file_path": "charts/platform/charts/litellm/models/swiss-ai/apertus-v1.5-70b.yaml",
                    "model_name": "swiss-ai/apertus-v1.5-70b",
                    "environments": ["staging", "prod"],
                    "model_info": {"access_groups": ["api", "chat"]},
                },
                {
                    "file_path": "charts/platform/charts/litellm/models/mistralai/mistral-small-2603.yaml",
                    "model_name": "mistralai/mistral-small-2603",
                    "environments": ["staging", "prod"],
                    "model_info": {"access_groups": ["chat"]},
                },
                {
                    "file_path": "charts/platform/charts/litellm/models/cohere/Cohere-embed-multilingual-v3.0.yaml",
                    "model_name": "Cohere/Cohere-embed-multilingual-v3.0",
                    "environments": ["staging", "prod"],
                    "model_info": {"access_groups": ["api"], "mode": "embedding"},
                },
            ]
            return checker

        # Active API chat model passes
        c_ok = _make_checker()
        c_ok._validate_e2e_model_for_env("swiss-ai/apertus-v1.5-70b", "prod", "charts/platform/values.yaml")
        self.assertEqual([i for i in c_ok.issues if i.category == "Platform E2E"], [])

        # Retired/missing model errors with close-match hint
        c_retired = _make_checker()
        c_retired._validate_e2e_model_for_env("swiss-ai/apertus-v1.5-8b", "prod", "charts/platform/values.yaml")
        errs = [i for i in c_retired.issues if i.severity == "ERROR" and i.category == "Platform E2E"]
        self.assertEqual(len(errs), 1)
        self.assertIn("not an active LiteLLM model", errs[0].message)
        self.assertIn("swiss-ai/apertus-v1.5-70b", errs[0].message)

        # Chat-only model without "api" access_group errors
        c_chat_only = _make_checker()
        c_chat_only._validate_e2e_model_for_env("mistralai/mistral-small-2603", "prod", "charts/platform/values.yaml")
        errs = [i for i in c_chat_only.issues if i.severity == "ERROR" and i.category == "Platform E2E"]
        self.assertEqual(len(errs), 1)
        self.assertIn("does not include 'api'", errs[0].message)

        # Non-chat embedding model errors
        c_embed = _make_checker()
        c_embed._validate_e2e_model_for_env("Cohere/Cohere-embed-multilingual-v3.0", "prod", "charts/platform/values.yaml")
        errs = [i for i in c_embed.issues if i.severity == "ERROR" and i.category == "Platform E2E"]
        self.assertEqual(len(errs), 1)
        self.assertIn("not chat-capable", errs[0].message)

        # Empty model errors
        c_empty = _make_checker()
        c_empty._validate_e2e_model_for_env("", "prod", "charts/platform/values.yaml")
        errs = [i for i in c_empty.issues if i.severity == "ERROR" and i.category == "Platform E2E"]
        self.assertEqual(len(errs), 1)
        self.assertIn("is empty", errs[0].message)


if __name__ == "__main__":
    unittest.main()
