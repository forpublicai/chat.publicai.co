#!/usr/bin/env python3
"""Regression tests for OpenWebUI workspace tools RCE hardening (Deployment + config-syncer)."""

import importlib.util
import os
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"
SYNC_SCRIPT = CHAT_CHART / "scripts" / "sync-openwebui-config.py"


def render_chat_chart(
    env_values_relpath: str, extra_args: list[str] | None = None
) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "chat",
        str(CHAT_CHART),
        "-f",
        str(CHAT_CHART / "values.yaml"),
        "-f",
        str(REPO_ROOT / env_values_relpath),
        *(extra_args or []),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


def find_resource(docs: list[dict], kind: str, name: str) -> dict | None:
    return next(
        (
            doc
            for doc in docs
            if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
        ),
        None,
    )


def env_map(container: dict) -> dict[str, str | None]:
    return {entry["name"]: entry.get("value") for entry in container.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestOpenWebUIToolsHardeningHelm(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_workspace_tools_disabled_and_sandbox_enabled_in_all_environments(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                syncer = find_resource(docs, "Job", "chat-config-syncer")
                self.assertIsNotNone(deploy)
                self.assertIsNotNone(syncer)

                ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
                self.assertEqual(ow_env.get("ENABLE_TOOLS"), "false")
                self.assertEqual(ow_env.get("ENABLE_TOOL_SANDBOX"), "true")
                self.assertEqual(ow_env.get("TOOL_SANDBOX_ENGINE"), "monty")
                self.assertEqual(ow_env.get("USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS"), "false")
                self.assertEqual(ow_env.get("USER_PERMISSIONS_WORKSPACE_TOOLS_IMPORT"), "false")
                self.assertEqual(ow_env.get("USER_PERMISSIONS_WORKSPACE_TOOLS_ALLOW_SHARING"), "false")
                self.assertEqual(ow_env.get("USER_PERMISSIONS_WORKSPACE_TOOLS_ALLOW_PUBLIC_SHARING"), "false")

                # Admin-only Functions (filters/toggles) must remain enabled
                self.assertNotEqual(ow_env.get("ENABLE_PLUGINS"), "false")
                self.assertNotEqual(ow_env.get("ENABLE_FUNCTIONS"), "false")

                syncer_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])
                self.assertEqual(syncer_env.get("ENFORCE_WORKSPACE_TOOLS_DISABLED"), "true")
                self.assertEqual(syncer_env.get("ENABLE_TOOL_SANDBOX"), "true")
                self.assertEqual(syncer_env.get("TOOL_SANDBOX_ENGINE"), "monty")

    def test_explicit_override_respected(self):
        docs = render_chat_chart(
            "argo/environments/staging/chat-values.yaml",
            extra_args=[
                "--set-string",
                "open-webui.app.enableTools=true",
                "--set-string",
                "open-webui.app.auth.userPermissionsWorkspaceToolsAccess=true",
            ],
        )
        deploy = find_resource(docs, "Deployment", "openwebui")
        syncer = find_resource(docs, "Job", "chat-config-syncer")
        ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
        syncer_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(ow_env.get("ENABLE_TOOLS"), "true")
        self.assertEqual(ow_env.get("USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS"), "true")
        self.assertEqual(syncer_env.get("ENFORCE_WORKSPACE_TOOLS_DISABLED"), "false")


class TestSyncOpenWebUIConfigToolsHardening(unittest.TestCase):
    def _load_sync_module(self):
        fake_psycopg2 = types.ModuleType("psycopg2")
        fake_extras = types.ModuleType("psycopg2.extras")

        class FakeJson:
            def __init__(self, adapted):
                self.adapted = adapted

        fake_extras.Json = FakeJson
        fake_psycopg2.extras = fake_extras

        with mock.patch.dict(sys.modules, {"psycopg2": fake_psycopg2, "psycopg2.extras": fake_extras}):
            spec = importlib.util.spec_from_file_location("sync_openwebui_config_tools", SYNC_SCRIPT)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    def _run_sync(self, existing_user_perms, group_rows, extra_env=None):
        mod = self._load_sync_module()
        upserts: dict[str, object] = {}
        group_updates: dict[str, object] = {}

        class FakeCursor:
            def __init__(self):
                self._last_sql = ""
                self._last_params = None

            def execute(self, sql, params=None):
                self._last_sql = sql
                self._last_params = params
                if "INSERT INTO config" in sql and params:
                    key, json_wrapper, _now = params
                    upserts[key] = json_wrapper.adapted
                elif 'UPDATE "group"' in sql and params:
                    json_wrapper, _now, gid = params
                    group_updates[gid] = json_wrapper.adapted

            def fetchone(self):
                if "system_model.%" in self._last_sql:
                    return (1,)
                if "SELECT value FROM config WHERE key" in self._last_sql:
                    return (existing_user_perms,) if existing_user_perms is not None else None
                if "to_regclass('public.\"group\"')" in self._last_sql:
                    return (True,)
                return None

            def fetchall(self):
                if 'FROM "group"' in self._last_sql:
                    return list(group_rows)
                return []

            def close(self):
                pass

        class FakeConn:
            def cursor(self):
                return FakeCursor()

            def commit(self):
                pass

            def close(self):
                pass

        env = {
            "DATABASE_URL": "postgresql://stub/openwebui",
            "LITELLM_ENDPOINT": "http://litellm-service.platform.svc.cluster.local:4000/v1",
            "DEFAULT_MODEL": "swiss-ai/apertus-v1.5-70b",
            "MODELS_CONFIG_FILE": "/nonexistent/models.yaml",
            **(extra_env or {}),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod, "wait_for_database_and_tables", return_value=FakeConn()):
                mod.sync_config()
        return upserts, group_updates

    def test_sync_disables_workspace_tools_in_persisted_config_and_groups_while_preserving_other_perms(self):
        existing_user_perms = {
            "workspace": {"models": False, "knowledge": False, "prompts": False, "tools": True},
            "sharing": {"public_models": False, "public_tools": True, "tools": True},
            "chat": {"controls": False, "file_upload": True},
            "features": {"web_search": True, "notes": True},
        }
        group_rows = [
            (
                "grp-plus",
                "Plus",
                {
                    "workspace": {"models": True, "knowledge": True, "prompts": True, "tools": True},
                    "sharing": {"models": False, "tools": False, "public_tools": False},
                },
            ),
            (
                "grp-api",
                "API Key Generation",
                {
                    "workspace": {"models": False, "tools": False, "tools_import": False},
                    "sharing": {"tools": False, "public_tools": False},
                },
            ),
        ]

        upserts, group_updates = self._run_sync(
            existing_user_perms,
            group_rows,
            extra_env={"ENFORCE_BARE_MINIMUM_LOCKDOWN": "false"},
        )

        self.assertIs(upserts.get("tools.sandbox.enable"), True)
        self.assertEqual(upserts.get("tools.sandbox.engine"), "monty")

        user_perms = upserts.get("user.permissions")
        self.assertIsInstance(user_perms, dict)
        self.assertIs(user_perms["workspace"]["tools"], False)
        self.assertIs(user_perms["workspace"]["tools_import"], False)
        self.assertIs(user_perms["sharing"]["tools"], False)
        self.assertIs(user_perms["sharing"]["public_tools"], False)
        # Other settings must be preserved untouched
        self.assertEqual(user_perms["chat"], {"controls": False, "file_upload": True})
        self.assertEqual(user_perms["features"], {"web_search": True, "notes": True})

        # Plus group had workspace.tools=True -> must be stripped while keeping models/knowledge/prompts=True
        self.assertIn("grp-plus", group_updates)
        self.assertIs(group_updates["grp-plus"]["workspace"]["tools"], False)
        self.assertIs(group_updates["grp-plus"]["workspace"]["tools_import"], False)
        self.assertIs(group_updates["grp-plus"]["workspace"]["models"], True)
        self.assertIs(group_updates["grp-plus"]["workspace"]["knowledge"], True)
        self.assertIs(group_updates["grp-plus"]["workspace"]["prompts"], True)
        # Already-hardened group should not be rewritten unnecessarily
        self.assertNotIn("grp-api", group_updates)

    def test_sync_skips_permission_stripping_when_explicitly_disabled(self):
        existing_user_perms = {"workspace": {"tools": True}}
        group_rows = [("grp-plus", "Plus", {"workspace": {"tools": True}})]

        upserts, group_updates = self._run_sync(
            existing_user_perms,
            group_rows,
            extra_env={
                "ENFORCE_BARE_MINIMUM_LOCKDOWN": "false",
                "ENFORCE_WORKSPACE_TOOLS_DISABLED": "false",
            },
        )
        self.assertNotIn("user.permissions", upserts)
        self.assertEqual(group_updates, {})


if __name__ == "__main__":
    unittest.main()
