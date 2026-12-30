#!/usr/bin/env python3
"""Regression tests for ALB edge blocking of OpenWebUI RCE paths and prod Cloudflare-only public-group ingress."""

import ipaddress
import json
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"

CLOUDFLARE_IPV4_CIDRS = [
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
]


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


class TestIngressOpenWebuiRceAndCloudflare(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/ingress-values.yaml",
        "argo/environments/staging/ingress-values.yaml",
    ]

    def test_openwebui_tools_and_functions_writes_blocked_before_catch_all(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_ingress_chart(env_file)
                web_ingress = next(d for d in docs if d["metadata"]["name"] == "web-public-ingress")
                annotations = web_ingress["metadata"]["annotations"]

                action_raw = annotations.get("alb.ingress.kubernetes.io/actions.block-openwebui-code-exec")
                self.assertIsNotNone(action_raw, f"Missing block-openwebui-code-exec action in {env_file}")
                action = json.loads(action_raw)
                self.assertEqual(action["type"], "fixed-response")
                self.assertEqual(action["fixedResponseConfig"]["statusCode"], "403")
                self.assertEqual(action["fixedResponseConfig"]["contentType"], "text/plain")

                cond_raw = annotations.get("alb.ingress.kubernetes.io/conditions.block-openwebui-code-exec")
                self.assertIsNotNone(cond_raw, f"Missing block-openwebui-code-exec condition in {env_file}")
                conds = json.loads(cond_raw)
                self.assertEqual(len(conds), 1)
                self.assertEqual(conds[0]["field"], "http-request-method")
                values = conds[0]["httpRequestMethodConfig"]["Values"]
                self.assertEqual(values, ["POST", "PUT", "PATCH"])
                # AWS ALB hard limit: max 5 evaluations per listener rule (1 host + 1 wildcard path + 3 methods = 5)
                self.assertLessEqual(1 + 1 + len(values), 5)

                paths = web_ingress["spec"]["rules"][0]["http"]["paths"]
                by_path = {p["path"]: p for p in paths}
                for blocked_path in ("/api/v1/tools*", "/api/v1/functions*", "/api/v1/utils/code*"):
                    self.assertIn(blocked_path, by_path, f"Missing {blocked_path} rule in {env_file}")
                    rule = by_path[blocked_path]
                    self.assertEqual(rule["pathType"], "ImplementationSpecific")
                    self.assertEqual(rule["backend"]["service"]["name"], "block-openwebui-code-exec")
                    self.assertEqual(rule["backend"]["service"]["port"], {"name": "use-annotation"})
                    self.assertLess(paths.index(rule), len(paths) - 1)

                # Block all HTTP methods on unconditionally mounted /api/v1/mcp* router
                mcp_action_raw = annotations.get("alb.ingress.kubernetes.io/actions.block-openwebui-mcp")
                self.assertIsNotNone(mcp_action_raw, f"Missing block-openwebui-mcp action in {env_file}")
                mcp_action = json.loads(mcp_action_raw)
                self.assertEqual(mcp_action["type"], "fixed-response")
                self.assertEqual(mcp_action["fixedResponseConfig"]["statusCode"], "403")
                self.assertEqual(mcp_action["fixedResponseConfig"]["contentType"], "text/plain")
                # No method condition so GET/POST/PUT/PATCH/DELETE all return 403 (2 ALB rule evaluations <= 5)
                self.assertNotIn("alb.ingress.kubernetes.io/conditions.block-openwebui-mcp", annotations)

                self.assertIn("/api/v1/mcp*", by_path, f"Missing /api/v1/mcp* rule in {env_file}")
                mcp_rule = by_path["/api/v1/mcp*"]
                self.assertEqual(mcp_rule["pathType"], "ImplementationSpecific")
                self.assertEqual(mcp_rule["backend"]["service"]["name"], "block-openwebui-mcp")
                self.assertEqual(mcp_rule["backend"]["service"]["port"], {"name": "use-annotation"})
                self.assertLess(paths.index(mcp_rule), len(paths) - 1)

                catch_all = paths[-1]
                self.assertEqual(catch_all["path"], "/")
                self.assertEqual(catch_all["backend"]["service"]["name"], "openwebui-service")

    def test_prod_public_and_api_groups_locked_down_to_loopback_cidr(self):
        docs = render_ingress_chart("argo/environments/prod/ingress-values.yaml")
        self.assertEqual(len(docs), 7)

        public_ingresses = [
            d
            for d in docs
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "public-group"
        ]
        self.assertEqual(
            {d["metadata"]["name"] for d in public_ingresses},
            {
                "web-public-ingress",
                "model-list-public-ingress",
                "clickstack-ingress",
                "status-public-ingress",
                "listmonk-public-ingress",
            },
        )

        api_ingresses = [
            d
            for d in docs
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "api-group"
        ]
        self.assertEqual(
            {d["metadata"]["name"] for d in api_ingresses},
            {
                "litellm-public-ingress",
                "lago-api-ingress",
            },
        )

        for doc in docs:
            name = doc["metadata"]["name"]
            cidrs_raw = doc["metadata"]["annotations"].get("alb.ingress.kubernetes.io/inbound-cidrs")
            self.assertEqual(
                cidrs_raw,
                "127.0.0.1/32",
                f"Prod ingress {name} must restrict inbound-cidrs to 127.0.0.1/32 during lockdown",
            )
            parsed = [ipaddress.IPv4Network(c.strip()) for c in cidrs_raw.split(",")]
            self.assertEqual(parsed, [ipaddress.IPv4Network("127.0.0.1/32")])

    def test_staging_public_group_not_restricted_to_cloudflare(self):
        docs = render_ingress_chart("argo/environments/staging/ingress-values.yaml")
        for doc in docs:
            ann = doc["metadata"]["annotations"]
            if ann.get("alb.ingress.kubernetes.io/group.name") == "public-group":
                self.assertNotIn(
                    "alb.ingress.kubernetes.io/inbound-cidrs",
                    ann,
                    f"Staging public-group ingress {doc['metadata']['name']} is direct-to-ALB and must not block non-Cloudflare traffic",
                )


if __name__ == "__main__":
    unittest.main()
