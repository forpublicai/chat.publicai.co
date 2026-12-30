#!/usr/bin/env python3
"""Regression tests for Listmonk least-privilege PostgreSQL role isolation."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
LISTMONK_CHART = REPO_ROOT / "charts" / "listmonk"


def render_listmonk_chart(env_values_relpath: str) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "listmonk",
        str(LISTMONK_CHART),
        "-f",
        str(LISTMONK_CHART / "values.yaml"),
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
class TestListmonkDBIsolation(unittest.TestCase):
    def test_prod_uses_scoped_listmonk_app_role_and_omits_master_db_init_secret(self):
        docs = render_listmonk_chart("argo/environments/prod/listmonk-values.yaml")
        es = find_resource(docs, "ExternalSecret", "listmonk-secrets")
        db_init_es = find_resource(docs, "ExternalSecret", "listmonk-db-init-secrets")
        db_init_job = find_resource(docs, "Job", "listmonk-db-initializer")

        self.assertIsNotNone(es)
        tpl_data = es["spec"]["target"]["template"]["data"]
        self.assertEqual(
            tpl_data["LISTMONK_db__user"],
            "listmonk_app",
            "Prod listmonk-secrets must connect as least-privilege listmonk_app role",
        )
        db_pw_ref = next(d for d in es["spec"]["data"] if d["secretKey"] == "DB_PASSWORD")
        self.assertEqual(db_pw_ref["remoteRef"]["key"], "prod/publicai/listmonk/db-password")
        self.assertNotEqual(db_pw_ref["remoteRef"]["key"], "prod/publicai/database/password")
        self.assertFalse(
            any(d["secretKey"] == "DB_USER" for d in es["spec"]["data"]),
            "Prod listmonk-secrets should not fetch master DB_USER from managedSecretsName",
        )

        self.assertIsNone(
            db_init_es,
            "Prod listmonk must not render listmonk-db-init-secrets when dbInitializer is disabled",
        )
        self.assertIsNone(db_init_job)

    def test_staging_preserves_postgres_bootstrap_and_db_initializer(self):
        docs = render_listmonk_chart("argo/environments/staging/listmonk-values.yaml")
        es = find_resource(docs, "ExternalSecret", "listmonk-secrets")
        db_init_es = find_resource(docs, "ExternalSecret", "listmonk-db-init-secrets")
        db_init_job = find_resource(docs, "Job", "listmonk-db-initializer")

        self.assertIsNotNone(es)
        self.assertEqual(es["spec"]["target"]["template"]["data"]["LISTMONK_db__user"], "{{ .DB_USER }}")
        self.assertIsNotNone(db_init_es)
        self.assertIsNotNone(db_init_job)


if __name__ == "__main__":
    unittest.main()
