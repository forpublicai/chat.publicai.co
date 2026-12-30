#!/usr/bin/env python3
"""Regression tests for pathType: Exact hardening on litellm-public-ingress."""

import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"

EXACT_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/models",
    "/v1/model/info",
    "/v1/embeddings",
    "/v1/rerank",
    "/rerank",
    "/v1/messages",
    "/spend/logs/v2",
    "/deprecated/chat/completions",
}

PREFIX_PATHS = {
    "/v1/responses",
    "/v1/files",
    "/v1/batches",
    "/v1/cloudflare",
    "/v1/systemone",
}


def render_ingress_chart(env_values_relpath: str) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "ingress",
        str(INGRESS_CHART),
        "-f",
        str(INGRESS_CHART / "values.yaml"),
        "-f",
        str(REPO_ROOT / env_values_relpath),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc and doc.get("kind") == "Ingress"]


class TestLiteLLMIngressExactPaths(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/ingress-values.yaml",
        "argo/environments/staging/ingress-values.yaml",
    ]

    def test_litellm_public_ingress_uses_exact_for_single_endpoints(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_ingress_chart(env_file)
                litellm_ingress = next(
                    d for d in docs if d["metadata"]["name"] == "litellm-public-ingress"
                )
                paths = litellm_ingress["spec"]["rules"][0]["http"]["paths"]
                by_path = {p["path"]: p for p in paths}

                self.assertEqual(set(by_path.keys()), EXACT_PATHS | PREFIX_PATHS)
                self.assertNotIn("/", by_path)
                self.assertNotIn("/v1", by_path)

                for path in EXACT_PATHS:
                    self.assertEqual(
                        by_path[path]["pathType"],
                        "Exact",
                        f"Expected pathType Exact for {path} in {env_file}",
                    )

                for path in PREFIX_PATHS:
                    self.assertEqual(
                        by_path[path]["pathType"],
                        "Prefix",
                        f"Expected pathType Prefix for subpath route {path} in {env_file}",
                    )


if __name__ == "__main__":
    unittest.main()
