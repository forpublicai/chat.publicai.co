#!/usr/bin/env python3
"""Regression tests for OpenWebUI RAG embedding batching, concurrency, and retry configuration."""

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

# AWS Bedrock cohere.embed-multilingual-v3 hard maximum texts per /invoke request
BEDROCK_COHERE_MAX_BATCH_SIZE = 96
# LiteLLM end-user rate-limit window (seconds) and OpenWebUI max Retry-After clamp (seconds)
LITELLM_RATE_LIMIT_WINDOW_SECONDS = 60
OPENWEBUI_RETRY_AFTER_CAP_SECONDS = 10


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
class TestRagEmbeddingHelmConfig(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_openwebui_and_config_syncer_render_batched_bounded_embedding_defaults(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                syncer = find_resource(docs, "Job", "chat-config-syncer")
                self.assertIsNotNone(deploy)
                self.assertIsNotNone(syncer)

                ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
                sync_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])

                # Canonical v0.14+ and legacy RAG_* env vars match and respect Bedrock Cohere limits
                self.assertEqual(ow_env.get("EMBEDDING_BATCH_SIZE"), "64")
                self.assertEqual(ow_env.get("RAG_EMBEDDING_BATCH_SIZE"), "64")
                batch_size = int(ow_env["EMBEDDING_BATCH_SIZE"])
                self.assertGreater(batch_size, 1)
                self.assertLessEqual(batch_size, BEDROCK_COHERE_MAX_BATCH_SIZE)

                self.assertEqual(ow_env.get("EMBEDDING_CONCURRENT_REQUESTS"), "4")
                self.assertEqual(ow_env.get("RAG_EMBEDDING_CONCURRENT_REQUESTS"), "4")
                self.assertGreater(int(ow_env["EMBEDDING_CONCURRENT_REQUESTS"]), 0)

                # Retry horizon must exceed LiteLLM's 60s window given OpenWebUI's 10s Retry-After cap
                self.assertEqual(ow_env.get("EMBEDDING_MAX_RETRIES"), "7")
                max_retries = int(ow_env["EMBEDDING_MAX_RETRIES"])
                self.assertGreater(
                    max_retries * OPENWEBUI_RETRY_AFTER_CAP_SECONDS,
                    LITELLM_RATE_LIMIT_WINDOW_SECONDS,
                )

                # config-syncer stays single-source-of-truth with Deployment values
                self.assertEqual(
                    sync_env.get("EMBEDDING_BATCH_SIZE"),
                    ow_env.get("EMBEDDING_BATCH_SIZE"),
                )
                self.assertEqual(
                    sync_env.get("EMBEDDING_CONCURRENT_REQUESTS"),
                    ow_env.get("EMBEDDING_CONCURRENT_REQUESTS"),
                )

    def test_explicit_zero_overrides_are_preserved(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.rag.embeddingBatchSize=32",
                "--set",
                "open-webui.app.rag.embeddingConcurrentRequests=0",
                "--set",
                "open-webui.app.rag.embeddingMaxRetries=0",
            ],
        )
        deploy = find_resource(docs, "Deployment", "openwebui")
        syncer = find_resource(docs, "Job", "chat-config-syncer")
        self.assertIsNotNone(deploy)
        self.assertIsNotNone(syncer)

        ow_env = env_map(deploy["spec"]["template"]["spec"]["containers"][0])
        sync_env = env_map(syncer["spec"]["template"]["spec"]["containers"][0])

        self.assertEqual(ow_env.get("EMBEDDING_BATCH_SIZE"), "32")
        self.assertEqual(ow_env.get("RAG_EMBEDDING_BATCH_SIZE"), "32")
        self.assertEqual(ow_env.get("EMBEDDING_CONCURRENT_REQUESTS"), "0")
        self.assertEqual(ow_env.get("RAG_EMBEDDING_CONCURRENT_REQUESTS"), "0")
        self.assertEqual(ow_env.get("EMBEDDING_MAX_RETRIES"), "0")
        self.assertEqual(sync_env.get("EMBEDDING_BATCH_SIZE"), "32")
        self.assertEqual(sync_env.get("EMBEDDING_CONCURRENT_REQUESTS"), "0")


class TestSyncOpenWebUIRagEmbeddingConfig(unittest.TestCase):
    def _load_sync_module(self):
        fake_psycopg2 = types.ModuleType("psycopg2")
        fake_extras = types.ModuleType("psycopg2.extras")

        class FakeJson:
            def __init__(self, adapted):
                self.adapted = adapted

        fake_extras.Json = FakeJson
        fake_psycopg2.extras = fake_extras

        with mock.patch.dict(
            sys.modules, {"psycopg2": fake_psycopg2, "psycopg2.extras": fake_extras}
        ):
            spec = importlib.util.spec_from_file_location(
                "sync_openwebui_config_rag_embed", SYNC_SCRIPT
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    def _run_sync(self, extra_env: dict[str, str] | None = None) -> dict[str, object]:
        mod = self._load_sync_module()
        upserts: dict[str, object] = {}

        class FakeCursor:
            def execute(self, sql, params=None):
                if "INSERT INTO config" in sql and params:
                    key, json_wrapper, _now = params
                    upserts[key] = json_wrapper.adapted

            def fetchone(self):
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
            "MODELS_CONFIG_FILE": "/nonexistent/models.yaml",
            **(extra_env or {}),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(
                mod, "wait_for_database_and_tables", return_value=FakeConn()
            ):
                mod.sync_config()
        return upserts

    def test_sync_config_upserts_integer_batch_size_and_concurrency_defaults(self):
        upserts = self._run_sync()
        batch = upserts.get("rag.embedding_batch_size")
        conc = upserts.get("rag.embedding_concurrent_requests")

        self.assertIs(type(batch), int)
        self.assertEqual(batch, 64)
        self.assertIs(type(conc), int)
        self.assertEqual(conc, 4)

    def test_sync_config_respects_env_overrides_including_zero_concurrency(self):
        upserts = self._run_sync(
            {"EMBEDDING_BATCH_SIZE": "96", "EMBEDDING_CONCURRENT_REQUESTS": "0"}
        )
        self.assertIs(type(upserts["rag.embedding_batch_size"]), int)
        self.assertEqual(upserts["rag.embedding_batch_size"], 96)
        self.assertIs(type(upserts["rag.embedding_concurrent_requests"]), int)
        self.assertEqual(upserts["rag.embedding_concurrent_requests"], 0)

    def test_sync_config_rejects_invalid_embedding_tuning_env(self):
        for bad_env in (
            {"EMBEDDING_BATCH_SIZE": "0"},
            {"EMBEDDING_BATCH_SIZE": "-5"},
            {"EMBEDDING_BATCH_SIZE": "abc"},
            {"EMBEDDING_CONCURRENT_REQUESTS": "-1"},
            {"EMBEDDING_CONCURRENT_REQUESTS": "not-an-int"},
        ):
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(ValueError):
                    self._run_sync(bad_env)


if __name__ == "__main__":
    unittest.main()
