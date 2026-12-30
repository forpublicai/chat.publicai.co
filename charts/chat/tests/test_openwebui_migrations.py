#!/usr/bin/env python3
"""Unit and Helm regression tests for zero-downtime, lock-bounded, per-revision, observable OpenWebUI migrations."""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"
MIGRATION_SCRIPT = (
    CHAT_CHART / "charts" / "open-webui" / "scripts" / "run-db-migrations.py"
)


@dataclass
class FakeScript:
    revision: str
    down_revision: str | tuple[str, ...] | None = None
    depends_on: str | tuple[str, ...] | None = None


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
class TestOpenWebUIMigrationHelmArchitecture(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_pre_deployment_sync_job_ordering_isolation_and_bounds(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                cm = find_resource(docs, "ConfigMap", "openwebui-db-migrations")
                job = find_resource(docs, "Job", "openwebui-db-migrations")
                deploy = find_resource(docs, "Deployment", "openwebui")
                db_init = find_resource(docs, "Job", "chat-db-initializer")
                syncer = find_resource(docs, "Job", "chat-config-syncer")

                self.assertIsNotNone(cm)
                self.assertIsNotNone(job)
                self.assertIsNotNone(deploy)
                self.assertIsNotNone(db_init)
                self.assertIsNotNone(syncer)

                # Sync-wave ordering: ConfigMap (-10) -> db-initializer (-5) -> db-migrations (-2) -> Deployment (0) -> config-syncer (PostSync 1)
                self.assertEqual(
                    cm["metadata"]["annotations"].get("argocd.argoproj.io/sync-wave"),
                    "-10",
                )
                job_ann = job["metadata"]["annotations"]
                self.assertEqual(job_ann.get("argocd.argoproj.io/hook"), "Sync")
                self.assertEqual(job_ann.get("argocd.argoproj.io/sync-wave"), "-2")
                self.assertEqual(
                    job_ann.get("argocd.argoproj.io/hook-delete-policy"),
                    "BeforeHookCreation",
                )

                # Job bounds & cleanup
                job_pod_spec = job["spec"]["template"]["spec"]
                self.assertEqual(job_pod_spec["restartPolicy"], "Never")
                # Least-privilege: migration Job omits Deployment's openwebui-sa S3 IRSA and K8s API token
                self.assertNotIn("serviceAccountName", job_pod_spec)
                self.assertIs(job_pod_spec.get("automountServiceAccountToken"), False)
                self.assertGreaterEqual(job["spec"]["activeDeadlineSeconds"], 1800)
                self.assertEqual(job["spec"]["backoffLimit"], 2)
                self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 600)

                # Job pod must NOT carry app=openwebui (which belongs to Service & PDB selector)
                job_labels = job["spec"]["template"]["metadata"]["labels"]
                self.assertNotEqual(job_labels.get("app"), "openwebui")
                self.assertEqual(job_labels.get("app.kubernetes.io/component"), "db-migrations")

                # Deployment keeps RollingUpdate (maxUnavailable: 0) so serving replicas are never removed
                self.assertEqual(deploy["spec"]["strategy"]["type"], "RollingUpdate")
                self.assertEqual(
                    deploy["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"], 0
                )
                self.assertEqual(
                    deploy["spec"]["strategy"]["rollingUpdate"]["maxSurge"], 1
                )

                # Job container mounts the ConfigMap, sets workingDir + PYTHONPATH for open_webui imports,
                # uses dedicated right-sized resources, and receives bounded lock, DDL lock_timeout, and OTel env vars
                container = job_pod_spec["containers"][0]
                self.assertEqual(container.get("workingDir"), "/app/backend")
                self.assertEqual(
                    container["command"], ["python3", "/migrations/run-db-migrations.py"]
                )
                if env_file.endswith("prod/chat-values.yaml"):
                    self.assertEqual(
                        container["resources"],
                        {
                            "requests": {"memory": "512Mi", "cpu": "100m"},
                            "limits": {"memory": "2Gi", "cpu": "1000m"},
                        },
                    )
                else:
                    self.assertEqual(
                        container["resources"],
                        {
                            "requests": {"memory": "256Mi", "cpu": "100m"},
                            "limits": {"memory": "1Gi", "cpu": "1000m"},
                        },
                    )
                c_env = env_map(container)
                self.assertEqual(c_env.get("PYTHONPATH"), "/app/backend")
                self.assertEqual(c_env.get("MIGRATION_RUNNER_MODE"), "job")
                self.assertEqual(c_env.get("MIGRATION_LOCK_TIMEOUT_SECONDS"), "300")
                self.assertEqual(c_env.get("MIGRATION_LOCK_POLL_INTERVAL_SECONDS"), "5")
                self.assertEqual(c_env.get("MIGRATION_LOCK_HEARTBEAT_SECONDS"), "30")
                self.assertEqual(c_env.get("MIGRATION_DDL_LOCK_TIMEOUT"), "10s")
                self.assertEqual(c_env.get("PGOPTIONS"), "-c lock_timeout=10s")
                self.assertEqual(c_env.get("OTEL_SERVICE_NAME"), "openwebui-db-migrations")
                self.assertEqual(
                    c_env.get("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT"),
                    "http://clickstack-otel-collector.clickstack.svc.cluster.local:4318",
                )
                self.assertIn(
                    "_ensure_open_webui_on_sys_path",
                    cm["data"]["run-db-migrations.py"],
                )

    def test_job_optional_service_account_override(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.migrations.job.serviceAccountName=custom-mig-sa",
            ],
        )
        job = find_resource(docs, "Job", "openwebui-db-migrations")
        self.assertIsNotNone(job)
        job_pod_spec = job["spec"]["template"]["spec"]
        self.assertEqual(job_pod_spec.get("serviceAccountName"), "custom-mig-sa")
        self.assertNotIn("automountServiceAccountToken", job_pod_spec)

    def test_ddl_lock_timeout_can_be_tuned_or_disabled(self):
        docs_custom = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=["--set", "open-webui.app.migrations.ddlLockTimeout=25s"],
        )
        job_custom = find_resource(docs_custom, "Job", "openwebui-db-migrations")
        c_env = env_map(job_custom["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(c_env.get("MIGRATION_DDL_LOCK_TIMEOUT"), "25s")
        self.assertEqual(c_env.get("PGOPTIONS"), "-c lock_timeout=25s")

        docs_disabled = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=["--set", "open-webui.app.migrations.ddlLockTimeout=0"],
        )
        job_disabled = find_resource(docs_disabled, "Job", "openwebui-db-migrations")
        d_env = env_map(job_disabled["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(d_env.get("MIGRATION_DDL_LOCK_TIMEOUT"), "0")
        self.assertNotIn("PGOPTIONS", d_env)

    def test_opt_in_init_container_uses_same_bounded_observable_runner(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.migrations.job.enabled=false",
                "--set",
                "open-webui.app.migrations.initContainer.enabled=true",
                "--set",
                "open-webui.app.migrations.lockWaitTimeoutSeconds=180",
            ],
        )
        self.assertIsNone(find_resource(docs, "Job", "openwebui-db-migrations"))
        cm = find_resource(docs, "ConfigMap", "openwebui-db-migrations")
        deploy = find_resource(docs, "Deployment", "openwebui")
        self.assertIsNotNone(cm)
        self.assertIsNotNone(deploy)

        pod_meta = deploy["spec"]["template"]["metadata"]
        self.assertIn("checksum/db-migrations", pod_meta.get("annotations", {}))

        pod_spec = deploy["spec"]["template"]["spec"]
        inits = pod_spec.get("initContainers", [])
        self.assertEqual(len(inits), 1)
        init = inits[0]
        self.assertEqual(init["name"], "db-migrations")
        self.assertEqual(init.get("workingDir"), "/app/backend")
        self.assertEqual(init["command"], ["python3", "/migrations/run-db-migrations.py"])
        self.assertEqual(
            init["resources"],
            {
                "requests": {"memory": "512Mi", "cpu": "100m"},
                "limits": {"memory": "2Gi", "cpu": "1000m"},
            },
        )
        i_env = env_map(init)
        self.assertEqual(i_env.get("PYTHONPATH"), "/app/backend")
        self.assertEqual(i_env.get("MIGRATION_RUNNER_MODE"), "init_container")
        self.assertEqual(i_env.get("MIGRATION_LOCK_TIMEOUT_SECONDS"), "180")
        self.assertEqual(i_env.get("MIGRATION_DDL_LOCK_TIMEOUT"), "10s")
        self.assertEqual(i_env.get("PGOPTIONS"), "-c lock_timeout=10s")
        self.assertEqual(i_env.get("OTEL_SERVICE_NAME"), "openwebui-db-migrations")
        self.assertEqual(
            i_env.get("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT"),
            "http://clickstack-otel-collector.clickstack.svc.cluster.local:4318",
        )
        self.assertEqual(
            env_map(pod_spec["containers"][0]).get("ENABLE_DB_MIGRATIONS"), "false"
        )
        volumes = {v["name"]: v for v in pod_spec.get("volumes", [])}
        self.assertIn("migration-script", volumes)
        self.assertEqual(
            volumes["migration-script"]["configMap"]["name"], "openwebui-db-migrations"
        )

    def test_disabling_both_job_and_init_omits_migration_resources(self):
        docs = render_chat_chart(
            "argo/environments/staging/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.migrations.job.enabled=false",
                "--set",
                "open-webui.app.migrations.initContainer.enabled=false",
            ],
        )
        self.assertIsNone(find_resource(docs, "Job", "openwebui-db-migrations"))
        self.assertIsNone(find_resource(docs, "ConfigMap", "openwebui-db-migrations"))
        deploy = find_resource(docs, "Deployment", "openwebui")
        self.assertIsNotNone(deploy)
        pod_spec = deploy["spec"]["template"]["spec"]
        self.assertEqual(pod_spec.get("initContainers", []), [])
        self.assertNotIn("ENABLE_DB_MIGRATIONS", env_map(pod_spec["containers"][0]))

    def test_recreate_with_migration_job_fails_helm_render(self):
        for env_file in self.ENV_FILES:
            for init_flag in ("false", "true"):
                with self.subTest(env=env_file, initContainer=init_flag):
                    cmd = [
                        "helm",
                        "template",
                        "chat",
                        str(CHAT_CHART),
                        "-f",
                        str(CHAT_CHART / "values.yaml"),
                        "-f",
                        str(REPO_ROOT / env_file),
                        "--set",
                        "open-webui.app.strategy.type=Recreate",
                        "--set",
                        "open-webui.app.migrations.job.enabled=true",
                        "--set",
                        f"open-webui.app.migrations.initContainer.enabled={init_flag}",
                    ]
                    res = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("strategy.type=Recreate", res.stderr)
                    self.assertIn("migrations.job.enabled=false", res.stderr)
                    self.assertIn("migrations.initContainer.enabled=true", res.stderr)
                    self.assertIn("lockWaitTimeoutSeconds", res.stderr)

    def test_breaking_upgrade_escape_hatch_recreate_with_init_container_renders(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.strategy.type=Recreate",
                "--set",
                "open-webui.app.migrations.job.enabled=false",
                "--set",
                "open-webui.app.migrations.initContainer.enabled=true",
                "--set",
                "open-webui.app.migrations.lockWaitTimeoutSeconds=7200",
                "--set",
                "open-webui.app.progressDeadlineSeconds=7200",
            ],
        )
        self.assertIsNone(find_resource(docs, "Job", "openwebui-db-migrations"))
        self.assertIsNotNone(find_resource(docs, "ConfigMap", "openwebui-db-migrations"))
        deploy = find_resource(docs, "Deployment", "openwebui")
        self.assertIsNotNone(deploy)
        self.assertEqual(deploy["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(deploy["spec"]["progressDeadlineSeconds"], 7200)
        pod_spec = deploy["spec"]["template"]["spec"]
        inits = pod_spec.get("initContainers", [])
        self.assertEqual(len(inits), 1)
        self.assertEqual(inits[0]["name"], "db-migrations")
        self.assertEqual(inits[0].get("workingDir"), "/app/backend")
        i_env = env_map(inits[0])
        self.assertEqual(i_env.get("PYTHONPATH"), "/app/backend")
        self.assertEqual(i_env.get("MIGRATION_RUNNER_MODE"), "init_container")
        self.assertEqual(i_env.get("MIGRATION_LOCK_TIMEOUT_SECONDS"), "7200")
        self.assertEqual(i_env.get("PGOPTIONS"), "-c lock_timeout=10s")
        self.assertEqual(
            env_map(pod_spec["containers"][0]).get("ENABLE_DB_MIGRATIONS"), "false"
        )

    def test_upgrade_service_skills_in_sync_and_document_job_vs_recreate_escape_hatch(self):
        for rel in (
            "SKILL.md",
            "references/component-playbooks.md",
        ):
            with self.subTest(file=rel):
                agents_doc = (
                    REPO_ROOT / ".agents" / "skills" / "upgrade-service" / rel
                ).read_text(encoding="utf-8")
                claude_doc = (
                    REPO_ROOT / ".claude" / "skills" / "upgrade-service" / rel
                ).read_text(encoding="utf-8")
                self.assertEqual(agents_doc, claude_doc)
                self.assertNotIn("Alembic/Peewee on boot", agents_doc)
                self.assertNotIn("automatically on container startup", agents_doc)
                self.assertIn("openwebui-db-migrations", agents_doc)
                self.assertIn("migrations.job.enabled: false", agents_doc)
                self.assertIn("migrations.initContainer.enabled: true", agents_doc)
                self.assertIn("strategy.type: Recreate", agents_doc)
                self.assertIn("long-held DDL locks", agents_doc)
                self.assertIn("lockWaitTimeoutSeconds", agents_doc)
                self.assertIn("1 replica", agents_doc)
                self.assertIn("maxReplicas: 1", agents_doc)
                self.assertIn("lock_timeout=10s", agents_doc)
                if rel.endswith("component-playbooks.md"):
                    self.assertIn("owui-mig-run:", agents_doc)
                    self.assertIn("pg_terminate_backend", agents_doc)
                    self.assertIn("retry.limit", agents_doc)
                    self.assertIn("automountServiceAccountToken: false", agents_doc)

    def test_clickstack_dashboards_include_openwebui_db_migrations_traces(self):
        for rel in (
            "argo/environments/prod/clickstack-values.yaml",
            "argo/environments/staging/clickstack-values.yaml",
        ):
            with self.subTest(values=rel):
                content = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertIn("ServiceName:openwebui-db-migrations", content)
                self.assertIn("openwebui-db-migrations", content)


class TestRunDbMigrationsBehavior(unittest.TestCase):
    def _load_module(
        self,
        fake_psycopg2,
        fake_upgrade,
        fake_heads=("a8c3e5f2d917",),
        fake_pending=(),
    ):
        fake_alembic = types.ModuleType("alembic")
        fake_command = types.ModuleType("alembic.command")
        fake_command.upgrade = fake_upgrade
        fake_config_mod = types.ModuleType("alembic.config")

        class FakeAlembicConfig:
            def __init__(self, path):
                self.path = path
                self.options = {}

            def set_main_option(self, k, v):
                self.options[k] = v

        fake_config_mod.Config = FakeAlembicConfig
        fake_script_mod = types.ModuleType("alembic.script")

        class FakeScriptDirectory:
            @classmethod
            def from_config(cls, _cfg):
                return cls()

            def get_heads(self):
                return list(fake_heads)

            def iterate_revisions(self, _upper, _lower):
                return iter(fake_pending)

        fake_script_mod.ScriptDirectory = FakeScriptDirectory
        fake_alembic.command = fake_command

        fake_owui = types.ModuleType("open_webui")
        fake_owui_env = types.ModuleType("open_webui.env")
        fake_owui_env.OPEN_WEBUI_DIR = "/app/backend/open_webui"
        fake_owui_internal = types.ModuleType("open_webui.internal")
        fake_owui_db = types.ModuleType("open_webui.internal.db")
        fake_owui_db.extract_ssl_params_from_url = lambda url: (url, {})
        fake_owui_db.reattach_ssl_params_to_url = lambda base, _params: base

        stubs = {
            "psycopg2": fake_psycopg2,
            "alembic": fake_alembic,
            "alembic.command": fake_command,
            "alembic.config": fake_config_mod,
            "alembic.script": fake_script_mod,
            "open_webui": fake_owui,
            "open_webui.env": fake_owui_env,
            "open_webui.internal": fake_owui_internal,
            "open_webui.internal.db": fake_owui_db,
        }
        with mock.patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location(
                "run_openwebui_db_migrations", MIGRATION_SCRIPT
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    def _make_fake_psycopg2(
        self,
        try_lock_sequence: list[bool],
        revisions_before: list[str] | None = None,
        revisions_after: list[str] | None = None,
        holder_row=(4242, "owui-mig:openwebui-db-migrations-abcde", "active", 915),
        orphan_rows=(),
    ):
        state = {
            "connect_kwargs": None,
            "try_lock_calls": 0,
            "unlocked_keys": [],
            "closed": False,
            "current_revisions": list(revisions_before or []),
            "revisions_after": (
                list(revisions_after)
                if revisions_after is not None
                else list(revisions_before or [])
            ),
            "upgraded": False,
        }

        class FakeCursor:
            def __init__(self):
                self._last_sql = ""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, sql, params=None):
                self._last_sql = sql
                if "pg_locks" in sql:
                    state["holder_query"] = (sql, params)
                if "owui-mig-run:%" in sql:
                    state["orphan_query"] = sql
                if "pg_advisory_unlock" in sql and params:
                    state["unlocked_keys"].append(params[0])

            def fetchone(self):
                if "pg_try_advisory_lock" in self._last_sql:
                    idx = state["try_lock_calls"]
                    state["try_lock_calls"] += 1
                    val = (
                        try_lock_sequence[idx]
                        if idx < len(try_lock_sequence)
                        else try_lock_sequence[-1]
                    )
                    return (val,)
                if "pg_locks" in self._last_sql:
                    return holder_row
                if "to_regclass" in self._last_sql:
                    revs = (
                        state["revisions_after"]
                        if state["upgraded"]
                        else state["current_revisions"]
                    )
                    return ("public.alembic_version",) if revs else (None,)
                return None

            def fetchall(self):
                if "owui-mig-run:%" in self._last_sql:
                    return list(orphan_rows)
                if "alembic_version" in self._last_sql:
                    revs = (
                        state["revisions_after"]
                        if state["upgraded"]
                        else state["current_revisions"]
                    )
                    return [(r,) for r in revs]
                return []

        class FakeConn:
            def __init__(self):
                self.autocommit = False

            def cursor(self):
                return FakeCursor()

            def close(self):
                state["closed"] = True

        fake_psycopg2 = types.ModuleType("psycopg2")

        def connect(dsn, **kwargs):
            state["dsn"] = dsn
            state["connect_kwargs"] = kwargs
            return FakeConn()

        fake_psycopg2.connect = connect
        return fake_psycopg2, state

    def test_success_steps_one_revision_per_transaction_with_pgoptions_and_telemetry(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["0bd252b206fb"],
            revisions_after=["a8c3e5f2d917"],
        )
        # iterate_revisions yields newest -> oldest
        pending_desc = [
            FakeScript("a8c3e5f2d917", down_revision="b7d4f1a2c960"),
            FakeScript("b7d4f1a2c960", down_revision="9f6c2a8d1b43"),
            FakeScript("9f6c2a8d1b43", down_revision="0bd252b206fb"),
        ]
        upgrade_calls = []

        def fake_upgrade(_cfg, target):
            upgrade_calls.append(
                (target, os.environ.get("PGOPTIONS"), os.environ.get("PGAPPNAME"))
            )
            state["current_revisions"] = [target]
            if target == "a8c3e5f2d917":
                state["upgraded"] = True

        mod = self._load_module(
            fake_psycopg2,
            fake_upgrade,
            fake_heads=("a8c3e5f2d917",),
            fake_pending=pending_desc,
        )

        posted = []

        class FakeResp:
            def close(self):
                pass

        def fake_urlopen(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return FakeResp()

        env = {
            "DATABASE_URL": "postgres://u:p@db:5432/openwebui?sslmode=require",
            "POD_NAME": "openwebui-db-migrations-xyz",
            "MIGRATION_RUNNER_MODE": "job",
            "MIGRATION_LOCK_TIMEOUT_SECONDS": "30",
            "MIGRATION_DDL_LOCK_TIMEOUT": "10s",
            "OTEL_SERVICE_NAME": "openwebui-db-migrations",
            "OTEL_EXPORTER_OTLP_HTTP_ENDPOINT": "http://collector:4318",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen):
                with redirect_stdout(buf):
                    result = mod.run_migrations()
            self.assertNotIn("PGOPTIONS", os.environ)
            self.assertNotIn("PGAPPNAME", os.environ)

        self.assertEqual(
            upgrade_calls,
            [
                ("9f6c2a8d1b43", "-c lock_timeout=10s", "owui-mig-run:openwebui-db-migrations-xyz"),
                ("b7d4f1a2c960", "-c lock_timeout=10s", "owui-mig-run:openwebui-db-migrations-xyz"),
                ("a8c3e5f2d917", "-c lock_timeout=10s", "owui-mig-run:openwebui-db-migrations-xyz"),
            ],
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["steps_planned"], 3)
        self.assertEqual(result["steps_completed"], 3)
        self.assertEqual(result["migrations_applied"], 3)
        self.assertEqual(result["ddl_lock_timeout"], "10s")
        self.assertEqual(state["unlocked_keys"], [7482910451928374])
        self.assertTrue(state["closed"])
        self.assertEqual(
            state["connect_kwargs"]["application_name"],
            "owui-mig:openwebui-db-migrations-xyz",
        )
        self.assertEqual(state["connect_kwargs"]["connect_timeout"], 15)

        # Verify structured JSON summary line
        json_lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.strip().startswith("{")
        ]
        self.assertEqual(len(json_lines), 1)
        summary = json_lines[0]
        self.assertEqual(summary["service"], "openwebui-db-migrations")
        self.assertEqual(summary["status"], "success")
        self.assertEqual(summary["steps_planned"], 3)
        self.assertEqual(summary["steps_completed"], 3)
        self.assertEqual(summary["migrations_applied"], 3)
        self.assertEqual(summary["ddl_lock_timeout"], "10s")
        self.assertEqual(summary["from_revisions"], "0bd252b206fb")
        self.assertEqual(summary["to_revisions"], "a8c3e5f2d917")
        self.assertIn("duration_seconds", summary)
        self.assertIn("migration_duration_seconds", summary)
        self.assertIn("lock_wait_seconds", summary)

        # Verify OTLP trace + metrics payloads
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0][0], "http://collector:4318/v1/traces")
        span = posted[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(span["name"], "openwebui.db_migrations")
        self.assertEqual(span["status"]["code"], 1)

        self.assertEqual(posted[1][0], "http://collector:4318/v1/metrics")
        metrics = posted[1][1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        metric_names = {m["name"] for m in metrics}
        self.assertEqual(
            metric_names,
            {
                "helper_job_last_run_status",
                "helper_job_last_duration_seconds",
                "openwebui_db_migration_duration_seconds",
                "openwebui_db_migration_lock_wait_seconds",
            },
        )
        status_metric = next(m for m in metrics if m["name"] == "helper_job_last_run_status")
        self.assertEqual(status_metric["gauge"]["dataPoints"][0]["asInt"], "1")

    def test_branch_and_merge_diamond_collapses_parallel_branches_to_merge_point(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["r0"],
            revisions_after=["r2"],
        )
        # r0 -> r1 -> (b1, b2) -> m -> r2  (reverse topological order)
        pending_desc = [
            FakeScript("r2", down_revision="m"),
            FakeScript("m", down_revision=("b1", "b2")),
            FakeScript("b2", down_revision="r1"),
            FakeScript("b1", down_revision="r1"),
            FakeScript("r1", down_revision="r0"),
        ]
        targets_called = []

        def fake_upgrade(_cfg, target):
            targets_called.append(target)
            state["current_revisions"] = [target]
            if target == "r2":
                state["upgraded"] = True

        mod = self._load_module(
            fake_psycopg2,
            fake_upgrade,
            fake_heads=("r2",),
            fake_pending=pending_desc,
        )
        env = {"DATABASE_URL": "postgresql://u:p@db:5432/openwebui"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(buf):
                result = mod.run_migrations()

        self.assertEqual(targets_called, ["r1", "m", "r2"])
        self.assertEqual(result["steps_planned"], 3)
        self.assertEqual(result["steps_completed"], 3)
        self.assertEqual(result["migrations_applied"], 5)

    def test_ddl_lock_timeout_55p03_fails_fast_records_partial_progress_and_unlocks(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["r0"],
        )
        pending_desc = [
            FakeScript("r3", down_revision="r2"),
            FakeScript("r2", down_revision="r1"),
            FakeScript("r1", down_revision="r0"),
        ]

        class SyntheticLockTimeout(RuntimeError):
            pgcode = "55P03"

        def fake_upgrade(_cfg, target):
            if target == "r1":
                state["current_revisions"] = ["r1"]
                return
            raise SyntheticLockTimeout("canceling statement due to lock timeout")

        mod = self._load_module(
            fake_psycopg2,
            fake_upgrade,
            fake_heads=("r3",),
            fake_pending=pending_desc,
        )
        posted = []

        class FakeResp:
            def close(self):
                pass

        def fake_urlopen(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return FakeResp()

        env = {
            "DATABASE_URL": "postgresql://u:p@db:5432/openwebui",
            "MIGRATION_DDL_LOCK_TIMEOUT": "10s",
            "OTEL_EXPORTER_OTLP_HTTP_ENDPOINT": "http://collector:4318",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen):
                with redirect_stdout(buf):
                    with self.assertRaises(SyntheticLockTimeout):
                        mod.run_migrations()

        self.assertEqual(state["unlocked_keys"], [7482910451928374])
        self.assertTrue(state["closed"])
        json_lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.strip().startswith("{")
        ]
        summary = json_lines[0]
        self.assertEqual(summary["status"], "ddl_lock_timeout")
        self.assertEqual(summary["steps_planned"], 3)
        self.assertEqual(summary["steps_completed"], 1)
        self.assertEqual(summary["migrations_applied"], 1)
        self.assertEqual(summary["from_revisions"], "r0")
        self.assertEqual(summary["to_revisions"], "r1")
        self.assertIn("lock_timeout", summary["error"])

        metrics = posted[1][1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        status_metric = next(m for m in metrics if m["name"] == "helper_job_last_run_status")
        self.assertEqual(status_metric["gauge"]["dataPoints"][0]["asInt"], "0")

    def test_pgoptions_helpers_preserve_existing_options_and_validate_duration(self):
        fake_psycopg2, _ = self._make_fake_psycopg2(try_lock_sequence=[True])
        mod = self._load_module(fake_psycopg2, lambda _cfg, _target: None)

        self.assertEqual(mod.normalize_ddl_lock_timeout(None), "10s")
        self.assertEqual(mod.normalize_ddl_lock_timeout("15s"), "15s")
        self.assertEqual(mod.normalize_ddl_lock_timeout("5000ms"), "5000ms")
        self.assertEqual(mod.normalize_ddl_lock_timeout("0"), "")
        self.assertEqual(mod.normalize_ddl_lock_timeout("0s"), "")
        self.assertEqual(mod.normalize_ddl_lock_timeout(""), "")
        with self.assertRaises(ValueError):
            mod.normalize_ddl_lock_timeout("10s -c statement_timeout=0")

        self.assertEqual(mod.build_pgoptions(None, "10s"), "-c lock_timeout=10s")
        self.assertEqual(
            mod.build_pgoptions("-c work_mem=64MB", "10s"),
            "-c work_mem=64MB -c lock_timeout=10s",
        )
        self.assertEqual(
            mod.build_pgoptions("-c lock_timeout=5s", "10s"),
            "-c lock_timeout=5s",
        )
        self.assertEqual(mod.build_pgoptions("-c work_mem=64MB", ""), "-c work_mem=64MB")

    def test_orphaned_alembic_backend_blocks_execution_and_releases_advisory_lock(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["0bd252b206fb"],
            orphan_rows=[
                (
                    9001,
                    "owui-mig-run:openwebui-db-migrations-old",
                    "active",
                    420,
                    "CREATE INDEX ix_message_parent_id ON message (parent_id)",
                )
            ],
        )
        upgrade_called = False

        def fake_upgrade(_cfg, _target):
            nonlocal upgrade_called
            upgrade_called = True

        mod = self._load_module(fake_psycopg2, fake_upgrade)
        env = {"DATABASE_URL": "postgresql://u:p@db:5432/openwebui"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(buf):
                with self.assertRaises(mod.OrphanedMigrationBackendError) as ctx:
                    mod.run_migrations()

        self.assertFalse(upgrade_called)
        self.assertEqual(state["unlocked_keys"], [7482910451928374])
        self.assertTrue(state["closed"])
        self.assertIn("pid=9001", str(ctx.exception))
        self.assertIn("pg_terminate_backend", str(ctx.exception))
        json_lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.strip().startswith("{")
        ]
        self.assertEqual(json_lines[0]["status"], "orphaned_backend")

    def test_lock_wait_polls_with_heartbeat_then_acquires(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[False, False, True],
            revisions_before=["a8c3e5f2d917"],
            revisions_after=["a8c3e5f2d917"],
        )
        mod = self._load_module(
            fake_psycopg2,
            lambda _cfg, _target: None,
            fake_heads=("a8c3e5f2d917",),
        )

        # Simulate monotonic clock advancing past heartbeat interval
        clock = iter([100.0, 100.0, 100.1, 131.0, 135.0, 136.0, 136.5, 137.0, 137.2])

        env = {
            "DATABASE_URL": "postgresql://u:p@db:5432/openwebui",
            "MIGRATION_LOCK_TIMEOUT_SECONDS": "300",
            "MIGRATION_LOCK_POLL_INTERVAL_SECONDS": "5",
            "MIGRATION_LOCK_HEARTBEAT_SECONDS": "30",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod.time, "monotonic", side_effect=lambda: next(clock)):
                with mock.patch.object(mod.time, "sleep"):
                    with redirect_stdout(buf):
                        result = mod.run_migrations()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["migrations_applied"], 0)
        self.assertEqual(state["try_lock_calls"], 3)
        self.assertEqual(state["unlocked_keys"], [7482910451928374])
        output = buf.getvalue()
        self.assertIn("Still waiting for PostgreSQL advisory lock", output)
        self.assertIn("holder_pid=4242", output)
        self.assertIn("owui-mig:openwebui-db-migrations-abcde", output)
        holder_sql, holder_params = state["holder_query"]
        self.assertIn("l.classid::text = %s", holder_sql)
        self.assertIn("l.objid::text = %s", holder_sql)
        self.assertNotIn("::oid", holder_sql.split("WHERE", 1)[1])
        self.assertEqual(holder_params, ("1742250", "3680472374"))

    def test_lock_wait_timeout_fails_fast_without_hanging_or_spurious_unlock(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[False],
            revisions_before=["0bd252b206fb"],
        )
        upgrade_called = False

        def fake_upgrade(_cfg, _target):
            nonlocal upgrade_called
            upgrade_called = True

        mod = self._load_module(fake_psycopg2, fake_upgrade)

        posted = []

        class FakeResp:
            def close(self):
                pass

        def fake_urlopen(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return FakeResp()

        # Advance clock immediately past the 10s lock wait deadline
        clock = iter([100.0, 100.0, 111.0, 111.1])
        env = {
            "DATABASE_URL": "postgresql://u:p@db:5432/openwebui",
            "MIGRATION_LOCK_TIMEOUT_SECONDS": "10",
            "MIGRATION_LOCK_POLL_INTERVAL_SECONDS": "2",
            "OTEL_EXPORTER_OTLP_HTTP_ENDPOINT": "http://collector:4318",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod.time, "monotonic", side_effect=lambda: next(clock)):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod.urllib.request, "urlopen", side_effect=fake_urlopen
                    ):
                        with redirect_stdout(buf):
                            with self.assertRaises(TimeoutError) as ctx:
                                mod.run_migrations()

        self.assertFalse(upgrade_called)
        self.assertEqual(state["unlocked_keys"], [])
        self.assertTrue(state["closed"])
        self.assertIn("holder_pid=4242", str(ctx.exception))

        json_lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.strip().startswith("{")
        ]
        self.assertEqual(json_lines[0]["status"], "lock_timeout")
        self.assertEqual(json_lines[0]["level"], "ERROR")

        # Verify OTLP failure telemetry emitted
        span = posted[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(span["status"]["code"], 2)
        metrics = posted[1][1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        status_metric = next(m for m in metrics if m["name"] == "helper_job_last_run_status")
        self.assertEqual(status_metric["gauge"]["dataPoints"][0]["asInt"], "0")

    def test_upgrade_failure_still_unlocks_advisory_lock_and_reports_error(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["0bd252b206fb"],
        )

        def failing_upgrade(_cfg, _target):
            raise RuntimeError("synthetic migration failure")

        mod = self._load_module(
            fake_psycopg2,
            failing_upgrade,
            fake_heads=("a8c3e5f2d917",),
            fake_pending=[FakeScript("a8c3e5f2d917", down_revision="0bd252b206fb")],
        )
        env = {"DATABASE_URL": "postgresql://u:p@db:5432/openwebui"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(buf):
                with self.assertRaisesRegex(RuntimeError, "synthetic migration failure"):
                    mod.run_migrations()

        self.assertEqual(state["unlocked_keys"], [7482910451928374])
        self.assertTrue(state["closed"])
        json_lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.strip().startswith("{")
        ]
        self.assertEqual(json_lines[0]["status"], "failed")
        self.assertIn("synthetic migration failure", json_lines[0]["error"])

    def test_otel_collector_outage_does_not_fail_migrations(self):
        fake_psycopg2, state = self._make_fake_psycopg2(
            try_lock_sequence=[True],
            revisions_before=["a8c3e5f2d917"],
            revisions_after=["a8c3e5f2d917"],
        )
        mod = self._load_module(
            fake_psycopg2,
            lambda _cfg, _target: None,
            fake_heads=("a8c3e5f2d917",),
        )
        env = {
            "DATABASE_URL": "postgresql://u:p@db:5432/openwebui",
            "OTEL_EXPORTER_OTLP_HTTP_ENDPOINT": "http://unreachable:4318",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(
                mod.urllib.request,
                "urlopen",
                side_effect=urllib.error.URLError("connection refused"),
            ):
                with redirect_stdout(buf):
                    result = mod.run_migrations()

        self.assertEqual(result["status"], "success")
        self.assertEqual(state["unlocked_keys"], [7482910451928374])

    def test_script_file_invocation_resolves_open_webui_without_pythonpath(self):
        """Regression: `python3 /migrations/run-db-migrations.py` puts `/migrations` on
        sys.path rather than cwd, so the runner must resolve `open_webui` from cwd
        even when PYTHONPATH does not include the backend directory.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Site-packages analogue: has psycopg2 + alembic, NOT open_webui
            deps_dir = tmp_path / "site_deps"
            deps_dir.mkdir()
            (deps_dir / "psycopg2.py").write_text(
                "\n".join(
                    [
                        "class _Cur:",
                        "    def __init__(self): self._sql = ''",
                        "    def __enter__(self): return self",
                        "    def __exit__(self, *a): return False",
                        "    def execute(self, sql, params=None): self._sql = sql",
                        "    def fetchone(self):",
                        "        if 'pg_try_advisory_lock' in self._sql: return (True,)",
                        "        if 'to_regclass' in self._sql: return ('public.alembic_version',)",
                        "        return None",
                        "    def fetchall(self):",
                        "        if 'alembic_version' in self._sql: return [('a8c3e5f2d917',)]",
                        "        return []",
                        "class _Conn:",
                        "    autocommit = False",
                        "    def cursor(self): return _Cur()",
                        "    def close(self): pass",
                        "def connect(*a, **kw): return _Conn()",
                    ]
                ),
                encoding="utf-8",
            )
            alembic_dir = deps_dir / "alembic"
            alembic_dir.mkdir()
            (alembic_dir / "__init__.py").write_text("", encoding="utf-8")
            (alembic_dir / "command.py").write_text(
                "def upgrade(cfg, target): pass\n", encoding="utf-8"
            )
            (alembic_dir / "config.py").write_text(
                "class Config:\n"
                "    def __init__(self, path): self.path = path\n"
                "    def set_main_option(self, k, v): pass\n",
                encoding="utf-8",
            )
            (alembic_dir / "script.py").write_text(
                "class ScriptDirectory:\n"
                "    @classmethod\n"
                "    def from_config(cls, cfg): return cls()\n"
                "    def get_heads(self): return ['a8c3e5f2d917']\n"
                "    def iterate_revisions(self, u, l): return iter(())\n",
                encoding="utf-8",
            )

            # Container WORKDIR analogue: contains open_webui/, NOT on PYTHONPATH
            workdir = tmp_path / "backend"
            (workdir / "open_webui" / "internal").mkdir(parents=True)
            (workdir / "open_webui" / "__init__.py").write_text("", encoding="utf-8")
            (workdir / "open_webui" / "env.py").write_text(
                f"OPEN_WEBUI_DIR = {str(workdir / 'open_webui')!r}\n",
                encoding="utf-8",
            )
            (workdir / "open_webui" / "internal" / "__init__.py").write_text(
                "", encoding="utf-8"
            )
            (workdir / "open_webui" / "internal" / "db.py").write_text(
                "def extract_ssl_params_from_url(url): return url, {}\n"
                "def reattach_ssl_params_to_url(base, params): return base\n",
                encoding="utf-8",
            )

            # Script mounted outside workdir, mirroring /migrations/run-db-migrations.py
            mounted_dir = tmp_path / "migrations"
            mounted_dir.mkdir()
            mounted_script = mounted_dir / "run-db-migrations.py"
            shutil.copy2(MIGRATION_SCRIPT, mounted_script)

            # Case 1: cwd=workdir, PYTHONPATH omits workdir (catches original bug directly)
            env_no_backend = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(deps_dir),
                "DATABASE_URL": "postgresql://u:p@db:5432/openwebui",
                "POD_NAME": "openwebui-db-migrations-subproc",
                "MIGRATION_RUNNER_MODE": "job",
            }
            res1 = subprocess.run(
                [sys.executable, str(mounted_script)],
                cwd=str(workdir),
                env=env_no_backend,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                res1.returncode,
                0,
                f"Script failed without workdir on PYTHONPATH:\nstdout={res1.stdout}\nstderr={res1.stderr}",
            )
            json_lines = [
                json.loads(line)
                for line in res1.stdout.splitlines()
                if line.strip().startswith("{")
            ]
            self.assertEqual(len(json_lines), 1)
            self.assertEqual(json_lines[0]["status"], "success")

            # Case 2: cwd outside workdir, PYTHONPATH includes workdir (matches K8s manifest env)
            other_cwd = tmp_path / "elsewhere"
            other_cwd.mkdir()
            env_with_backend = {
                **env_no_backend,
                "PYTHONPATH": f"{workdir}{os.pathsep}{deps_dir}",
                "MIGRATION_RUNNER_MODE": "init_container",
            }
            res2 = subprocess.run(
                [sys.executable, str(mounted_script)],
                cwd=str(other_cwd),
                env=env_with_backend,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                res2.returncode,
                0,
                f"Script failed with workdir on PYTHONPATH:\nstdout={res2.stdout}\nstderr={res2.stderr}",
            )


def _docker_image_present(image: str) -> bool:
    if not shutil.which("docker"):
        return False
    res = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestOpenWebUIMigrationRealImageSmoke(unittest.TestCase):
    IMAGE = "ghcr.io/open-webui/open-webui:v0.14.3"

    @unittest.skipUnless(
        _docker_image_present("ghcr.io/open-webui/open-webui:v0.14.3"),
        "local docker image ghcr.io/open-webui/open-webui:v0.14.3 not present",
    )
    def test_rendered_job_and_init_container_import_open_webui_in_real_image(self):
        """Execute the exact rendered ConfigMap script, command, workingDir, and PYTHONPATH
        inside the real ghcr.io/open-webui/open-webui:v0.14.3 image for both Sync Job
        and Recreate+initContainer escape-hatch modes, plus a no-PYTHONPATH fallback check.
        """
        job_docs = render_chat_chart("argo/environments/prod/chat-values.yaml")
        cm = find_resource(job_docs, "ConfigMap", "openwebui-db-migrations")
        job = find_resource(job_docs, "Job", "openwebui-db-migrations")
        self.assertIsNotNone(cm)
        self.assertIsNotNone(job)
        job_container = job["spec"]["template"]["spec"]["containers"][0]

        recreate_docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.strategy.type=Recreate",
                "--set",
                "open-webui.app.migrations.job.enabled=false",
                "--set",
                "open-webui.app.migrations.initContainer.enabled=true",
            ],
        )
        deploy = find_resource(recreate_docs, "Deployment", "openwebui")
        self.assertIsNotNone(deploy)
        init_container = deploy["spec"]["template"]["spec"]["initContainers"][0]

        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp) / "run-db-migrations.py"
            script_path.write_text(
                cm["data"]["run-db-migrations.py"], encoding="utf-8"
            )

            cases = [
                ("sync_job", job_container, True),
                ("recreate_init_container", init_container, True),
                ("script_fallback_without_pythonpath", job_container, False),
            ]
            for label, container, pass_pythonpath in cases:
                with self.subTest(mode=label):
                    c_env = env_map(container)
                    docker_cmd = [
                        "docker",
                        "run",
                        "--rm",
                        "--network=none",
                        "--entrypoint",
                        "",
                        "-v",
                        f"{script_path}:/migrations/run-db-migrations.py:ro",
                        "-e",
                        "DATABASE_URL=postgresql://u:p@127.0.0.1:1/openwebui",
                        "-e",
                        "WEBUI_SECRET_KEY=smoke-test-secret",
                        "-e",
                        "POD_NAME=openwebui-smoke",
                        "-e",
                        "MIGRATION_CONNECT_TIMEOUT_SECONDS=1",
                        "-e",
                        f"MIGRATION_RUNNER_MODE={c_env.get('MIGRATION_RUNNER_MODE', 'job')}",
                    ]
                    if container.get("workingDir"):
                        docker_cmd.extend(["-w", container["workingDir"]])
                    if pass_pythonpath and c_env.get("PYTHONPATH"):
                        docker_cmd.extend(["-e", f"PYTHONPATH={c_env['PYTHONPATH']}"])
                    docker_cmd.append(container["image"])
                    docker_cmd.extend(container["command"])

                    res = subprocess.run(
                        docker_cmd,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    combined = res.stdout + "\n" + res.stderr
                    self.assertNotIn(
                        "ModuleNotFoundError",
                        combined,
                        f"{label} hit ModuleNotFoundError in real image:\n{combined}",
                    )
                    # Script must reach run_migrations(), fail only on unreachable DB, and emit JSON summary
                    self.assertEqual(res.returncode, 1, combined)
                    json_lines = [
                        json.loads(line)
                        for line in res.stdout.splitlines()
                        if line.strip().startswith("{")
                    ]
                    self.assertEqual(
                        len(json_lines),
                        1,
                        f"Expected structured telemetry JSON from {label}:\n{combined}",
                    )
                    self.assertEqual(json_lines[0]["service"], "openwebui-db-migrations")
                    self.assertEqual(json_lines[0]["status"], "failed")
                    self.assertNotIn("ModuleNotFoundError", json_lines[0].get("error", ""))


if __name__ == "__main__":
    unittest.main()
