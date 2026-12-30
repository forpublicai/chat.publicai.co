#!/usr/bin/env python3
"""Regression tests for OpenWebUI least-privilege PostgreSQL role isolation."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"


def render_chat_chart(env_values_relpath: str) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "chat",
        str(CHAT_CHART),
        "-f",
        str(CHAT_CHART / "values.yaml"),
        "-f",
        str(REPO_ROOT / env_values_relpath),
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


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestOpenWebUIDBIsolation(unittest.TestCase):
    def test_prod_uses_scoped_openwebui_app_role_and_omits_master_db_credentials(self):
        docs = render_chat_chart("argo/environments/prod/chat-values.yaml")
        es = find_resource(docs, "ExternalSecret", "chat-secrets")
        db_init = find_resource(docs, "Job", "chat-db-initializer")

        self.assertIsNotNone(es)
        tpl_data = es["spec"]["target"]["template"]["data"]
        self.assertTrue(
            tpl_data["DATABASE_URL"].startswith("postgresql://openwebui_app:"),
            "Prod OpenWebUI DATABASE_URL must connect as least-privilege openwebui_app role",
        )
        self.assertTrue(tpl_data["databaseUrl"].startswith("postgresql://openwebui_app:"))
        self.assertNotIn(
            "MASTER_DATABASE_URL",
            tpl_data,
            "Prod chat-secrets must never expose MASTER_DATABASE_URL",
        )

        db_pw_ref = next(d for d in es["spec"]["data"] if d["secretKey"] == "DB_PASSWORD")
        self.assertEqual(db_pw_ref["remoteRef"]["key"], "prod/publicai/open-webui/db-password")
        self.assertNotEqual(db_pw_ref["remoteRef"]["key"], "prod/publicai/database/password")
        self.assertIsNone(
            db_init,
            "chat-db-initializer must be omitted when using scoped non-master DB role",
        )

    def test_staging_preserves_postgres_bootstrap_until_scoped_role_is_configured(self):
        docs = render_chat_chart("argo/environments/staging/chat-values.yaml")
        es = find_resource(docs, "ExternalSecret", "chat-secrets")
        db_init = find_resource(docs, "Job", "chat-db-initializer")

        self.assertIsNotNone(es)
        tpl_data = es["spec"]["target"]["template"]["data"]
        self.assertTrue(tpl_data["DATABASE_URL"].startswith("postgresql://postgres:"))
        self.assertIn("MASTER_DATABASE_URL", tpl_data)
        self.assertIsNotNone(db_init)


if __name__ == "__main__":
    unittest.main()
