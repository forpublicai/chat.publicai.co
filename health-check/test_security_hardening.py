#!/usr/bin/env python3
"""Security unit tests for health-check secret isolation and browser environment scrubbing."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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
                "INFOMANIAK_API_KEY": "supplier-ok-key",
            },
        ):
            for forbidden in ("LITELLM_MASTER_KEY", "LAGO_API_KEY", "AUTH0_MGMT_CLIENT_SECRET", "STRIPE_API_KEY"):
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
            ):
                self.assertNotIn(secret_key, safe_env)


if __name__ == "__main__":
    unittest.main()
