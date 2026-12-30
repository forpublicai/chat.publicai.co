#!/usr/bin/env python3
"""Regression tests for ALB ingress path blocking on OpenWebUI public channel webhooks."""

import json
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"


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
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


class TestWebPublicIngressWebhookBlock(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/ingress-values.yaml",
        "argo/environments/staging/ingress-values.yaml",
    ]

    def test_channel_webhooks_blocked_before_catch_all(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_ingress_chart(env_file)
                web_ingress = next(
                    d for d in docs if d.get("kind") == "Ingress" and d["metadata"]["name"] == "web-public-ingress"
                )
                annotations = web_ingress["metadata"]["annotations"]
                action_raw = annotations.get("alb.ingress.kubernetes.io/actions.block-channel-webhooks")
                self.assertIsNotNone(action_raw, f"Missing fixed-response action annotation in {env_file}")

                action = json.loads(action_raw)
                self.assertEqual(action["type"], "fixed-response")
                self.assertEqual(action["fixedResponseConfig"]["statusCode"], "404")
                self.assertEqual(action["fixedResponseConfig"]["contentType"], "text/plain")

                paths = web_ingress["spec"]["rules"][0]["http"]["paths"]
                self.assertGreaterEqual(len(paths), 2)

                block_rule = paths[0]
                self.assertEqual(block_rule["path"], "/api/v1/channels/webhooks")
                self.assertEqual(block_rule["pathType"], "Prefix")
                self.assertEqual(block_rule["backend"]["service"]["name"], "block-channel-webhooks")
                self.assertEqual(block_rule["backend"]["service"]["port"], {"name": "use-annotation"})

                catch_all = paths[-1]
                self.assertEqual(catch_all["path"], "/")
                self.assertEqual(catch_all["pathType"], "Prefix")
                self.assertEqual(catch_all["backend"]["service"]["name"], "openwebui-service")
                self.assertEqual(catch_all["backend"]["service"]["port"], {"number": 8080})

    def test_existing_service_paths_unchanged(self):
        docs = render_ingress_chart("argo/environments/prod/ingress-values.yaml")
        litellm_ingress = next(
            d for d in docs if d.get("kind") == "Ingress" and d["metadata"]["name"] == "litellm-public-ingress"
        )
        paths = litellm_ingress["spec"]["rules"][0]["http"]["paths"]
        self.assertTrue(all(p["backend"]["service"]["name"] == "litellm-service" for p in paths))
        self.assertTrue(all(p["backend"]["service"]["port"] == {"number": 4000} for p in paths))


if __name__ == "__main__":
    unittest.main()
