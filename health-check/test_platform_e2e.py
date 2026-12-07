from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
