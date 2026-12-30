#!/usr/bin/env python3
"""Regression tests for LiteLLM and Lago least-privilege PostgreSQL role isolation."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
PLATFORM_CHART = REPO_ROOT / "charts" / "platform"


def render_platform_chart(env_values_relpath: str) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "platform",
        str(PLATFORM_CHART),
        "-f",
        str(PLATFORM_CHART / "values.yaml"),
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
class TestPlatformDBIsolation(unittest.TestCase):
    def test_prod_litellm_and_lago_use_scoped_roles_and_never_master_db_secret(self):
        docs = render_platform_chart("argo/environments/prod/platform-values.yaml")
        litellm_es = find_resource(docs, "ExternalSecret", "litellm-secrets")
        lago_es = find_resource(docs, "ExternalSecret", "lago-db-secrets")
        db_init_es = find_resource(docs, "ExternalSecret", "platform-db-init-secrets")
        db_init_job = find_resource(docs, "Job", "platform-db-initializer")

        self.assertIsNotNone(litellm_es)
        litellm_tpl = litellm_es["spec"]["target"]["template"]["data"]
        self.assertTrue(
            litellm_tpl["database_url"].startswith("postgresql://litellm_app:"),
            "Prod LiteLLM database_url must connect as least-privilege litellm_app role",
        )
        litellm_pw_ref = next(
            d for d in litellm_es["spec"]["data"] if d["secretKey"] == "DB_PASSWORD"
        )
        self.assertEqual(litellm_pw_ref["remoteRef"]["key"], "prod/publicai/litellm/db-password")
        self.assertNotEqual(litellm_pw_ref["remoteRef"]["key"], "prod/publicai/database/password")

        self.assertIsNotNone(lago_es)
        lago_tpl = lago_es["spec"]["target"]["template"]["data"]
        self.assertTrue(
            lago_tpl["databaseUrl"].startswith("postgresql://lago_app:"),
            "Prod Lago databaseUrl must connect as least-privilege lago_app role",
        )
        lago_pw_ref = next(d for d in lago_es["spec"]["data"] if d["secretKey"] == "DB_PASSWORD")
        self.assertEqual(lago_pw_ref["remoteRef"]["key"], "prod/publicai/lago/db-password")
        self.assertNotEqual(lago_pw_ref["remoteRef"]["key"], "prod/publicai/database/password")

        self.assertIsNone(db_init_es, "Prod platform must not render platform-db-init-secrets")
        self.assertIsNone(db_init_job, "Prod platform must not render platform-db-initializer")

    def test_staging_preserves_postgres_bootstrap_until_scoped_roles_are_configured(self):
        docs = render_platform_chart("argo/environments/staging/platform-values.yaml")
        litellm_es = find_resource(docs, "ExternalSecret", "litellm-secrets")
        lago_es = find_resource(docs, "ExternalSecret", "lago-db-secrets")

        self.assertIsNotNone(litellm_es)
        self.assertTrue(
            litellm_es["spec"]["target"]["template"]["data"]["database_url"].startswith(
                "postgresql://postgres:"
            )
        )
        self.assertIsNotNone(lago_es)
        self.assertTrue(
            lago_es["spec"]["target"]["template"]["data"]["databaseUrl"].startswith(
                "postgresql://postgres:"
            )
        )


if __name__ == "__main__":
    unittest.main()
