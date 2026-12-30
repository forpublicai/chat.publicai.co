#!/usr/bin/env python3
"""Regression tests for OpenWebUI v0.14.3 staging upgrade, migration safety, cookies, and config sync."""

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
class TestOpenWebUIV014Upgrade(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/staging/chat-values.yaml",
        "argo/environments/prod/chat-values.yaml",
    ]

    def test_both_staging_and_prod_target_v0143_with_rolling_update_and_migration_job(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                syncer = find_resource(docs, "Job", "chat-config-syncer")
                mig_job = find_resource(docs, "Job", "openwebui-db-migrations")
                mig_cm = find_resource(docs, "ConfigMap", "openwebui-db-migrations")
                pdb = find_resource(docs, "PodDisruptionBudget", "openwebui-pdb")
                self.assertIsNotNone(deploy)
                self.assertIsNotNone(syncer)
                self.assertIsNotNone(mig_job)
                self.assertIsNotNone(mig_cm)
                self.assertIsNotNone(pdb, f"PodDisruptionBudget must be enabled in {env_file}")
                self.assertEqual(pdb["spec"].get("minAvailable"), 1)

                self.assertEqual(
                    deploy["spec"]["template"]["spec"]["containers"][0]["image"],
                    "ghcr.io/open-webui/open-webui:v0.14.3",
                )
                self.assertEqual(
                    syncer["spec"]["template"]["spec"]["containers"][0]["image"],
                    "ghcr.io/open-webui/open-webui:v0.14.3",
                )
                self.assertEqual(
                    deploy["spec"]["strategy"],
                    {
                        "type": "RollingUpdate",
                        "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1},
                    },
                )

                # Migrations run in pre-Deployment Sync hook Job (wave -2), not per-pod initContainer
                pod_spec = deploy["spec"]["template"]["spec"]
                self.assertEqual(pod_spec.get("initContainers", []), [])

                mig_container = mig_job["spec"]["template"]["spec"]["containers"][0]
                self.assertEqual(mig_container["name"], "db-migrations")
                self.assertEqual(
                    mig_container["image"], "ghcr.io/open-webui/open-webui:v0.14.3"
                )
                script = mig_cm["data"]["run-db-migrations.py"]
                self.assertIn("pg_try_advisory_lock", script)
                self.assertIn("pg_advisory_unlock", script)
                self.assertIn("command.upgrade(alembic_cfg", script)

                mig_env = env_map(mig_container)
                mig_env_names = {entry["name"] for entry in mig_container["env"]}
                self.assertIn("DATABASE_URL", mig_env_names)
                self.assertIn("WEBUI_SECRET_KEY", mig_env_names)
                self.assertIn("POD_NAME", mig_env_names)
                self.assertEqual(mig_env.get("ENABLE_DB_MIGRATIONS"), "false")
                self.assertEqual(mig_env.get("PYTHONUNBUFFERED"), "1")
                self.assertEqual(mig_env.get("MIGRATION_LOCK_TIMEOUT_SECONDS"), "300")
                self.assertEqual(mig_env.get("MIGRATION_DDL_LOCK_TIMEOUT"), "10s")
                self.assertEqual(mig_env.get("PGOPTIONS"), "-c lock_timeout=10s")
                self.assertEqual(mig_env.get("OTEL_SERVICE_NAME"), "openwebui-db-migrations")

                main_container = pod_spec["containers"][0]
                main_env = env_map(main_container)
                self.assertEqual(main_env.get("ENABLE_DB_MIGRATIONS"), "false")
                self.assertEqual(main_container["readinessProbe"]["httpGet"]["path"], "/ready")

    def test_prod_preserves_sizing_hpa_headroom_and_anti_affinity(self):
        docs = render_chat_chart("argo/environments/prod/chat-values.yaml")
        deploy = find_resource(docs, "Deployment", "openwebui")
        mig_job = find_resource(docs, "Job", "openwebui-db-migrations")
        hpa = find_resource(docs, "HorizontalPodAutoscaler", "openwebui-hpa")
        self.assertIsNotNone(deploy)
        self.assertIsNotNone(mig_job)
        self.assertIsNotNone(hpa)

        # Deployment keeps a crisp rollout deadline while the migration Job gets >= 2h (~3x headroom over 39m12s prod backfill)
        self.assertEqual(deploy["spec"].get("progressDeadlineSeconds"), 600)
        self.assertGreaterEqual(mig_job["spec"].get("activeDeadlineSeconds", 0), 7200)
        # HPA owns replica count in prod
        self.assertNotIn("replicas", deploy["spec"])
        self.assertEqual(hpa["spec"]["minReplicas"], 2)
        self.assertEqual(hpa["spec"]["maxReplicas"], 5)

        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        self.assertEqual(container["resources"]["requests"], {"memory": "2Gi", "cpu": "250m"})
        self.assertEqual(container["resources"]["limits"], {"memory": "6Gi", "cpu": "1500m"})

        # Prod avoids both Lago (platform) and ClickHouse (clickstack)
        anti_terms = pod_spec["affinity"]["podAntiAffinity"][
            "preferredDuringSchedulingIgnoredDuringExecution"
        ]
        anti_namespaces = {
            ns
            for term in anti_terms
            for ns in term.get("podAffinityTerm", {}).get("namespaces", [])
        }
        self.assertIn("platform", anti_namespaces)
        self.assertIn("clickstack", anti_namespaces)

    def test_long_term_stability_and_abuse_guardrails_in_all_environments(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                self.assertIsNotNone(deploy)
                ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])

                # Prevent unbounded /app/backend/data/uploads accumulation on S3-backed pods
                self.assertEqual(ow_env.get("STORAGE_PROVIDER"), "s3")
                self.assertEqual(ow_env.get("STORAGE_LOCAL_CACHE"), "false")

                # Close unused v0.14 public automation webhook receiver & bound tool/subagent loops
                self.assertEqual(ow_env.get("ENABLE_AUTOMATION_WEBHOOKS"), "false")
                self.assertEqual(ow_env.get("CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS"), "256")
                self.assertEqual(ow_env.get("SUBAGENTS_MAX_CONCURRENT"), "20")
                self.assertEqual(ow_env.get("SUBAGENTS_MAX_ASYNC"), "20")
                self.assertEqual(ow_env.get("SUBAGENTS_MAX_ITERATIONS"), "30")
                self.assertEqual(ow_env.get("SUBAGENTS_MAX_OUTPUT"), "30000")

    def test_session_cookies_proxy_sso_audit_otel_and_rag_intact_in_all_environments(self):
        expected_urls = {
            "argo/environments/staging/chat-values.yaml": "https://chat.ai-staging.chat",
            "argo/environments/prod/chat-values.yaml": "https://chat.publicai.co",
        }
        for env_file, base_url in expected_urls.items():
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                self.assertIsNotNone(deploy)
                ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])

                # Proxy headers & v0.14.2+ HTTP-only secure cookies / session settings
                self.assertEqual(ow_env.get("FORWARDED_ALLOW_IPS"), "*")
                self.assertEqual(ow_env.get("WEBUI_SESSION_COOKIE_SECURE"), "true")
                self.assertEqual(ow_env.get("WEBUI_AUTH_COOKIE_SECURE"), "true")
                self.assertEqual(ow_env.get("WEBUI_SESSION_COOKIE_SAME_SITE"), "lax")
                self.assertEqual(ow_env.get("WEBUI_AUTH_COOKIE_SAME_SITE"), "lax")
                self.assertEqual(ow_env.get("BROWSER_SESSION_MAX_AGE"), "4w")
                self.assertEqual(ow_env.get("SESSION_MAX_AGE"), "90d")
                self.assertEqual(ow_env.get("ENABLE_BROWSER_SESSION_BINDING"), "true")
                self.assertNotIn("JWT_EXPIRES_IN", ow_env)

                # SSO sign-in settings intact
                self.assertEqual(ow_env.get("WEBUI_URL"), base_url)
                self.assertEqual(ow_env.get("CORS_ALLOW_ORIGIN"), base_url)
                self.assertEqual(ow_env.get("ENABLE_OAUTH_SIGNUP"), "true")
                self.assertEqual(ow_env.get("ENABLE_LOGIN_FORM"), "false")
                self.assertEqual(ow_env.get("WEBUI_AUTH_SIGNOUT_REDIRECT_URL"), f"{base_url}/auth")

                # Audit logging intact
                self.assertEqual(ow_env.get("AUDIT_LOG_LEVEL"), "METADATA")
                self.assertEqual(ow_env.get("ENABLE_AUDIT_STDOUT"), "true")
                self.assertEqual(ow_env.get("ENABLE_AUDIT_LOGS_FILE"), "false")

                # OTel intact
                self.assertEqual(ow_env.get("ENABLE_OTEL"), "true")
                self.assertEqual(ow_env.get("ENABLE_OTEL_TRACES"), "true")
                self.assertEqual(ow_env.get("ENABLE_OTEL_METRICS"), "true")
                self.assertEqual(ow_env.get("ENABLE_OTEL_LOGS"), "true")
                self.assertEqual(ow_env.get("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"), "NO_CONTENT")
                self.assertEqual(ow_env.get("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS"), "health,healthz,ready,metrics")

                # Canonical v0.14+ RAG & System model env vars plus legacy fallbacks
                self.assertEqual(ow_env.get("EMBEDDING_ENGINE"), "openai")
                self.assertEqual(ow_env.get("RAG_EMBEDDING_ENGINE"), "openai")
                self.assertEqual(ow_env.get("EMBEDDING_MODEL"), "Cohere/Cohere-embed-multilingual-v3.0")
                self.assertEqual(ow_env.get("RERANKING_ENGINE"), "external")
                self.assertEqual(ow_env.get("RERANKING_MODEL"), "Cohere/rerank-v3.5")
                self.assertEqual(
                    ow_env.get("EXTERNAL_RERANKER_URL"),
                    "http://litellm-service.platform.svc.cluster.local:4000/v1/rerank",
                )
                self.assertEqual(ow_env.get("SYSTEM_MODEL"), "swiss-ai/apertus-v1.5-70b")
                self.assertEqual(ow_env.get("SYSTEM_MODEL_EXTERNAL"), "swiss-ai/apertus-v1.5-70b")
                self.assertEqual(ow_env.get("TASK_MODEL"), "swiss-ai/apertus-v1.5-70b")
                self.assertEqual(ow_env.get("TASK_MODEL_EXTERNAL"), "swiss-ai/apertus-v1.5-70b")

    def test_cookie_secure_auto_disables_for_http_local_default(self):
        docs = render_chat_chart(
            "argo/environments/staging/chat-values.yaml",
            extra_args=["--set", "open-webui.app.webuiUrl=http://localhost:8080"],
        )
        deploy = find_resource(docs, "Deployment", "openwebui")
        self.assertIsNotNone(deploy)
        ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(ow_env.get("WEBUI_SESSION_COOKIE_SECURE"), "false")
        self.assertEqual(ow_env.get("WEBUI_AUTH_COOKIE_SECURE"), "false")


class TestSyncOpenWebUIConfigV014Keys(unittest.TestCase):
    def _load_sync_module(self):
        fake_psycopg2 = types.ModuleType("psycopg2")
        fake_extras = types.ModuleType("psycopg2.extras")

        class FakeJson:
            def __init__(self, adapted):
                self.adapted = adapted

        fake_extras.Json = FakeJson
        fake_psycopg2.extras = fake_extras

        with mock.patch.dict(sys.modules, {"psycopg2": fake_psycopg2, "psycopg2.extras": fake_extras}):
            spec = importlib.util.spec_from_file_location("sync_openwebui_config_v14", SYNC_SCRIPT)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    def _run_sync(self, has_system_model_rows: bool) -> dict[str, object]:
        mod = self._load_sync_module()
        upserts: dict[str, object] = {}

        class FakeCursor:
            def __init__(self):
                self._last_sql = ""

            def execute(self, sql, params=None):
                self._last_sql = sql
                if "INSERT INTO config" in sql and params:
                    key, json_wrapper, _now = params
                    upserts[key] = json_wrapper.adapted

            def fetchone(self):
                if "system_model.%" in self._last_sql:
                    return (1,) if has_system_model_rows else None
                return None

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
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod, "wait_for_database_and_tables", return_value=FakeConn()):
                mod.sync_config()
        return upserts

    def test_v014_db_writes_system_model_keys(self):
        upserts = self._run_sync(has_system_model_rows=True)
        self.assertEqual(upserts.get("system_model.default"), "swiss-ai/apertus-v1.5-70b")
        self.assertEqual(upserts.get("system_model.external"), "swiss-ai/apertus-v1.5-70b")
        self.assertNotIn("task.model.default", upserts)
        self.assertNotIn("task.model.external", upserts)

    def test_v012_db_writes_task_model_keys(self):
        upserts = self._run_sync(has_system_model_rows=False)
        self.assertEqual(upserts.get("task.model.default"), "swiss-ai/apertus-v1.5-70b")
        self.assertEqual(upserts.get("task.model.external"), "swiss-ai/apertus-v1.5-70b")
        self.assertNotIn("system_model.default", upserts)
        self.assertNotIn("system_model.external", upserts)


if __name__ == "__main__":
    unittest.main()
