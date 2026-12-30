#!/usr/bin/env python3
"""Regression tests for OpenWebUI bare-minimum attack-surface lockdown (Deployment + config-syncer)."""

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
class TestOpenWebUIBareMinimumLockdownHelm(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    REQUIRED_FALSE_ENV_VARS = (
        # Env-only kill-switches
        "ENABLE_TOOLS",
        "ENABLE_TOOL_SERVERS",
        "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS",
        "ENABLE_RUNTIMES",
        "ENABLE_KB_EXEC",
        "ENABLE_SCIM",
        "ENABLE_OPENAI_API_PASSTHROUGH",
        "ENABLE_INITIAL_ADMIN_SIGNUP",
        "ENABLE_PUBLIC_ACTIVE_USERS_COUNT",
        "ENABLE_PROFILE_IMAGE_URL_FORWARDING",
        "ENABLE_PYODIDE_FILE_PERSISTENCE",
        "ENABLE_EASTER_EGGS",
        "ENABLE_LOCAL_WEB_FETCH",
        "ENABLE_OLLAMA_API",
        # Feature kill-switches
        "ENABLE_API_KEYS",
        "ENABLE_PASSWORD_CHANGE_FORM",
        "ENABLE_CODE_EXECUTION",
        "ENABLE_CODE_INTERPRETER",
        "ENABLE_AUTOMATIONS",
        "ENABLE_AUTOMATION_WEBHOOKS",
        "ENABLE_SUBAGENTS",
        "ENABLE_TETHER",
        "ENABLE_TASKS",
        "ENABLE_APPS",
        "ENABLE_PROGRAMMATIC_TOOL_CALLING",
        "ENABLE_TOOL_SEARCH",
        "ENABLE_USER_WEBHOOKS",
        "ENABLE_CALENDAR",
        "ENABLE_CALENDAR_CALDAV",
        "ENABLE_CALENDAR_PUBLISHING",
        "ENABLE_CALENDAR_SUBSCRIPTIONS",
        "ENABLE_GOOGLE_DRIVE_INTEGRATION",
        "ENABLE_ONEDRIVE_INTEGRATION",
        "ENABLE_DIRECT_CONNECTIONS",
        "ENABLE_LDAP",
        "ENABLE_CHANNELS",
        "ENABLE_ENCRYPTED_CHANNELS",
        "ENABLE_COMMENTS",
        "ENABLE_TEAMS",
        "ENABLE_NOTES",
        "ENABLE_CANVAS",
        "ENABLE_ARTIFACTS",
        "ENABLE_FOLDERS",
        "ENABLE_MEMORIES",
        "ENABLE_MEMORY_BACKGROUND_REVIEW",
        "ENABLE_COMMUNITY_SHARING",
        "ENABLE_USER_STATUS",
        "ENABLE_NOTIFICATIONS",
        "ENABLE_IMAGE_GENERATION",
        "ENABLE_IMAGE_EDIT",
        "ENABLE_VIDEO_GENERATION",
        # Default user permissions locked down
        "USER_PERMISSIONS_WORKSPACE_MODELS_ACCESS",
        "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS",
        "USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS",
        "USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS",
        "USER_PERMISSIONS_WORKSPACE_SKILLS_ACCESS",
        "USER_PERMISSIONS_CHAT_WEB_UPLOAD",
        "USER_PERMISSIONS_CHAT_SHARE",
        "USER_PERMISSIONS_CHAT_VALVES",
        "USER_PERMISSIONS_CHAT_SYSTEM_PROMPT",
        "USER_PERMISSIONS_CHAT_PARAMS",
        "USER_PERMISSIONS_FEATURES_API_KEYS",
        "USER_PERMISSIONS_FEATURES_NOTES",
        "USER_PERMISSIONS_FEATURES_CANVAS",
        "USER_PERMISSIONS_FEATURES_ARTIFACTS",
        "USER_PERMISSIONS_FEATURES_FOLDERS",
        "USER_PERMISSIONS_FEATURES_CHANNELS",
        "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER",
        "USER_PERMISSIONS_FEATURES_MEMORIES",
        "USER_PERMISSIONS_FEATURES_SUBAGENTS",
        "USER_PERMISSIONS_FEATURES_AUTOMATIONS",
        "USER_PERMISSIONS_FEATURES_CALENDAR",
        "USER_PERMISSIONS_FEATURES_USER_WEBHOOKS",
        "USER_PERMISSIONS_FEATURES_TETHER",
    )

    def test_bare_minimum_lockdown_enforced_in_all_environments(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                syncer = find_resource(docs, "Job", "chat-config-syncer")
                self.assertIsNotNone(deploy)
                self.assertIsNotNone(syncer)

                ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
                for var in self.REQUIRED_FALSE_ENV_VARS:
                    self.assertEqual(
                        ow_env.get(var),
                        "false",
                        f"{var} must be 'false' in {env_file}",
                    )

                # Core chat, SSO, SearxNG web search, and admin-only Functions remain active
                self.assertEqual(ow_env.get("ENABLE_OAUTH_SIGNUP"), "true")
                self.assertEqual(ow_env.get("ENABLE_WEB_SEARCH"), "true")
                self.assertNotEqual(ow_env.get("ENABLE_PLUGINS"), "false")
                self.assertNotEqual(ow_env.get("ENABLE_FUNCTIONS"), "false")

                syncer_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])
                self.assertEqual(syncer_env.get("ENFORCE_BARE_MINIMUM_LOCKDOWN"), "true")

    def test_hardening_override_respected(self):
        docs = render_chat_chart(
            "argo/environments/staging/chat-values.yaml",
            extra_args=[
                "--set-string",
                "open-webui.app.hardening.bareMinimumLockdown=false",
                "--set-string",
                "open-webui.app.hardening.enableNotes=true",
            ],
        )
        deploy = find_resource(docs, "Deployment", "openwebui")
        syncer = find_resource(docs, "Job", "chat-config-syncer")
        ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
        syncer_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(ow_env.get("ENABLE_NOTES"), "true")
        self.assertEqual(syncer_env.get("ENFORCE_BARE_MINIMUM_LOCKDOWN"), "false")


class TestSyncOpenWebUIBareMinimumLockdown(unittest.TestCase):
    def _load_sync_module(self):
        fake_psycopg2 = types.ModuleType("psycopg2")
        fake_extras = types.ModuleType("psycopg2.extras")

        class FakeJson:
            def __init__(self, adapted):
                self.adapted = adapted

        fake_extras.Json = FakeJson
        fake_psycopg2.extras = fake_extras

        with mock.patch.dict(sys.modules, {"psycopg2": fake_psycopg2, "psycopg2.extras": fake_extras}):
            spec = importlib.util.spec_from_file_location("sync_openwebui_config_lockdown", SYNC_SCRIPT)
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

            def execute(self, sql, params=None):
                self._last_sql = sql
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
        return mod, upserts, group_updates

    def test_sync_enforces_all_disabled_feature_keys_and_bare_minimum_permissions(self):
        permissive_user_perms = {
            "workspace": {"models": True, "knowledge": True, "prompts": True, "tools": True, "skills": True},
            "sharing": {"public_chats": True, "public_tools": True, "notes": True},
            "chat": {"controls": True, "valves": True, "web_upload": True, "share": True, "file_upload": True},
            "features": {
                "api_keys": True,
                "notes": True,
                "canvas": True,
                "artifacts": True,
                "channels": True,
                "calendar": True,
                "automations": True,
                "tether": True,
                "webhooks": True,
                "code_interpreter": True,
                "web_search": True,
            },
        }
        group_rows = [
            (
                "grp-plus",
                "Plus",
                {
                    "workspace": {"models": True, "knowledge": True, "prompts": True, "tools": True},
                    "features": {"api_keys": True, "notes": True, "calendar": True},
                },
            ),
        ]

        mod, upserts, group_updates = self._run_sync(permissive_user_perms, group_rows)

        # Every non-essential feature key must be persisted as False
        for key in mod.BARE_MINIMUM_DISABLED_CONFIG_KEYS:
            self.assertIs(upserts.get(key), False, f"config['{key}'] must be False")

        # User permissions: all workspace/sharing/access_grants False; only core chat + web_search True
        user_perms = upserts["user.permissions"]
        self.assertTrue(all(v is False for v in user_perms["workspace"].values()))
        self.assertTrue(all(v is False for v in user_perms["sharing"].values()))
        self.assertTrue(all(v is False for v in user_perms["access_grants"].values()))
        self.assertIs(user_perms["chat"]["file_upload"], True)
        self.assertIs(user_perms["chat"]["web_upload"], False)
        self.assertIs(user_perms["chat"]["share"], False)
        self.assertIs(user_perms["chat"]["valves"], False)
        self.assertIs(user_perms["features"]["web_search"], True)
        for feat_key, feat_val in user_perms["features"].items():
            if feat_key != "web_search":
                self.assertIs(feat_val, False, f"features.{feat_key} must be False")
        self.assertIs(user_perms["settings"]["interface"], True)

        # Group permissions also hardened to bare minimum
        self.assertIn("grp-plus", group_updates)
        self.assertTrue(all(v is False for v in group_updates["grp-plus"]["workspace"].values()))
        self.assertIs(group_updates["grp-plus"]["features"]["api_keys"], False)
        self.assertIs(group_updates["grp-plus"]["features"]["calendar"], False)
        self.assertIs(group_updates["grp-plus"]["features"]["web_search"], True)


if __name__ == "__main__":
    unittest.main()
