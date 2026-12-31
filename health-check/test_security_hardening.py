#!/usr/bin/env python3
"""Security unit tests for health-check secret isolation and browser environment scrubbing."""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import litellm as litellm_probe  # noqa: E402
import platform_e2e as e2e  # noqa: E402
import suppliers  # noqa: E402


class TestHealthCheckSecurity(unittest.TestCase):
    def test_suppliers_blocks_forbidden_admin_secret_env_vars(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "LITELLM_MASTER_KEY": "sk-master-secret",
                "LAGO_API_KEY": "lago-secret",
                "AUTH0_MGMT_CLIENT_SECRET": "auth0-secret",
                "PUBLICAI_ORIGIN_SECRET": "origin-secret",
                "INFOMANIAK_API_KEY": "supplier-ok-key",
            },
        ):
            for forbidden in (
                "LITELLM_MASTER_KEY",
                "LAGO_API_KEY",
                "AUTH0_MGMT_CLIENT_SECRET",
                "STRIPE_API_KEY",
                "PUBLICAI_ORIGIN_SECRET",
            ):
                with self.assertRaises(ValueError):
                    suppliers.resolve_api_key(f"os.environ/{forbidden}")
            self.assertEqual(suppliers.resolve_api_key("os.environ/INFOMANIAK_API_KEY"), "supplier-ok-key")

    def test_playwright_browser_env_scrubs_all_api_secrets(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "PATH": "/usr/bin:/bin",
                "HOME": "/tmp",
                "LAGO_API_KEY": "secret-lago",
                "ZUPLO_API_KEY": "secret-zuplo",
                "AUTH0_MGMT_CLIENT_SECRET": "secret-auth0",
                "AGENTMAIL_API_KEY": "secret-agentmail",
                "STRIPE_API_KEY": "secret-stripe",
                "LITELLM_MASTER_KEY": "secret-master",
                "PUBLICAI_ORIGIN_SECRET": "secret-origin",
            },
            clear=True,
        ):
            safe_env = e2e._sanitized_browser_env()
            self.assertEqual(safe_env.get("PATH"), "/usr/bin:/bin")
            self.assertEqual(safe_env.get("HOME"), "/tmp")
            for secret_key in (
                "LAGO_API_KEY",
                "ZUPLO_API_KEY",
                "AUTH0_MGMT_CLIENT_SECRET",
                "AGENTMAIL_API_KEY",
                "STRIPE_API_KEY",
                "LITELLM_MASTER_KEY",
                "PUBLICAI_ORIGIN_SECRET",
            ):
                self.assertNotIn(secret_key, safe_env)

    def test_litellm_probe_attaches_origin_secret_header_when_configured(self) -> None:
        seen_headers: list[dict[str, str]] = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._buf = io.BytesIO(body)

            def read(self) -> bytes:
                return self._buf.read()

            def readline(self) -> bytes:
                return self._buf.readline()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, context=None, timeout=None):
            seen_headers.append(dict(req.header_items()))
            if req.full_url.endswith("/v1/models"):
                return _FakeResp(json.dumps({"data": [{"id": "test/model"}]}).encode("utf-8"))
            return _FakeResp(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')

        with mock.patch.dict(os.environ, {"PUBLICAI_ORIGIN_SECRET": "origin-abc-123"}, clear=False):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                models, err = litellm_probe.list_models("https://api-internal.publicai.co", "sk-test")
                self.assertIsNone(err)
                self.assertEqual(models, ["test/model"])
                ok, _ttft, err2 = litellm_probe.measure_ttft("https://api-internal.publicai.co", "test/model", "sk-test")
                self.assertTrue(ok)
                self.assertIsNone(err2)

        self.assertEqual(len(seen_headers), 2)
        for hdrs in seen_headers:
            lowered = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(lowered.get("x-publicai-origin-secret"), "origin-abc-123")

    def test_platform_e2e_sends_origin_secret_only_to_lago(self) -> None:
        with mock.patch.dict(os.environ, {"PUBLICAI_ORIGIN_SECRET": "origin-e2e-xyz"}, clear=False):
            cfg = e2e.E2EConfig.from_env()
        self.assertEqual(cfg.origin_secret, "origin-e2e-xyz")

        cfg.lago_api_key = "lago-key"
        cfg.zuplo_api_key = "zuplo-key"
        cfg.zuplo_bucket_name = "bucket-1"
        cfg.inbox_email = "publicaitests@agentmail.to"

        recorded: list[tuple[str, dict[str, str]]] = []

        class _FakeHttpxResp:
            def __init__(self, status_code: int = 200, payload: dict | None = None):
                self.status_code = status_code
                self._payload = payload or {}
                self.text = json.dumps(self._payload)

            def json(self):
                return self._payload

        class _FakeClient:
            def get(self, url, headers=None, params=None):
                recorded.append((url, dict(headers or {})))
                if "dev.zuplo.com" in url:
                    return _FakeHttpxResp(200, {"data": [{"name": "cust-uuid-1"}]})
                return _FakeHttpxResp(200, {"customers": []})

            def delete(self, url, headers=None, params=None):
                recorded.append((url, dict(headers or {})))
                return _FakeHttpxResp(200, {})

        errors = e2e.cleanup_single_account(
            _FakeClient(),
            cfg,
            target_email="publicaitests+abc12345@agentmail.to",
            consumer_uuid="cust-uuid-1",
            zuplo_bucket="bucket-1",
        )
        self.assertEqual(errors, [])

        lago_calls = [(u, h) for u, h in recorded if "lago-api.publicai.co" in u]
        zuplo_calls = [(u, h) for u, h in recorded if "dev.zuplo.com" in u]
        self.assertGreaterEqual(len(lago_calls), 3)
        self.assertGreaterEqual(len(zuplo_calls), 1)
        for url, hdrs in lago_calls:
            self.assertEqual(hdrs.get("X-PublicAI-Origin-Secret"), "origin-e2e-xyz", f"Missing origin secret on {url}")
        for url, hdrs in zuplo_calls:
            self.assertNotIn("X-PublicAI-Origin-Secret", hdrs, f"Must not leak origin secret to {url}")


if __name__ == "__main__":
    unittest.main()
