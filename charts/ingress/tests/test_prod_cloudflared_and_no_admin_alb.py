#!/usr/bin/env python3
"""Regression tests for production Cloudflare Tunnel deployment and admin-group ALB removal."""

import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"
CLOUDFLARED_CHART = REPO_ROOT / "charts" / "cloudflared"


def render_chart(chart_dir: Path, release_name: str, namespace: str, *values_relpaths: str) -> list[dict]:
    cmd = ["helm", "template", release_name, str(chart_dir), "-n", namespace]
    for rel in values_relpaths:
        cmd.extend(["-f", str(REPO_ROOT / rel)])
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


class TestProdCloudflaredAndNoAdminAlb(unittest.TestCase):
    def test_prod_has_no_admin_group_ingresses_and_keeps_clickstack_public(self):
        docs = render_chart(
            INGRESS_CHART,
            "ingress",
            "platform",
            "charts/ingress/values.yaml",
            "argo/environments/prod/ingress-values.yaml",
        )
        ingresses = [d for d in docs if d.get("kind") == "Ingress"]

        admin_ingresses = [
            d["metadata"]["name"]
            for d in ingresses
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "admin-group"
        ]
        self.assertEqual(admin_ingresses, [], f"Expected no prod admin-group ingresses, found: {admin_ingresses}")

        by_name = {d["metadata"]["name"]: d for d in ingresses}
        self.assertEqual(
            set(by_name.keys()),
            {
                "web-public-ingress",
                "model-list-public-ingress",
                "litellm-public-ingress",
                "lago-api-ingress",
                "clickstack-ingress",
                "status-public-ingress",
                "listmonk-public-ingress",
            },
        )

        clickstack = by_name["clickstack-ingress"]
        self.assertEqual(
            clickstack["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name"),
            "public-group",
        )
        self.assertEqual(clickstack["spec"]["rules"][0]["host"], "clickstack.publicai.co")

    def test_cloudflared_is_production_only_in_argo(self):
        prod_app = REPO_ROOT / "argo" / "apps" / "production" / "cloudflared.yaml"
        staging_app = REPO_ROOT / "argo" / "apps" / "staging" / "cloudflared.yaml"
        self.assertTrue(prod_app.exists(), "Expected prod Argo CD application argo/apps/production/cloudflared.yaml")
        self.assertFalse(staging_app.exists(), "cloudflared must not be registered in argo/apps/staging/")

        app_doc = yaml.safe_load(prod_app.read_text())
        self.assertEqual(app_doc["kind"], "Application")
        self.assertEqual(app_doc["spec"]["source"]["targetRevision"], "main")
        self.assertEqual(app_doc["spec"]["source"]["path"], "charts/cloudflared")
        self.assertEqual(app_doc["spec"]["destination"]["namespace"], "cloudflared")

    def test_cloudflared_prod_manifests_render_validly(self):
        docs = render_chart(
            CLOUDFLARED_CHART,
            "cloudflared",
            "cloudflared",
            "charts/cloudflared/values.yaml",
            "argo/environments/prod/cloudflared-values.yaml",
        )
        by_kind = {d["kind"]: d for d in docs}
        self.assertIn("ExternalSecret", by_kind)
        self.assertIn("Deployment", by_kind)
        self.assertIn("PodDisruptionBudget", by_kind)

        ext_secret = by_kind["ExternalSecret"]
        self.assertEqual(ext_secret["metadata"]["namespace"], "cloudflared")
        self.assertEqual(ext_secret["spec"]["secretStoreRef"]["name"], "aws-secretsmanager")
        self.assertEqual(ext_secret["spec"]["secretStoreRef"]["kind"], "ClusterSecretStore")
        self.assertEqual(ext_secret["spec"]["data"][0]["secretKey"], "TUNNEL_TOKEN")
        self.assertEqual(
            ext_secret["spec"]["data"][0]["remoteRef"],
            {"key": "prod/publicai/cloudflared/tunnel-token", "property": "token"},
        )

        deploy = by_kind["Deployment"]
        self.assertEqual(deploy["metadata"]["namespace"], "cloudflared")
        self.assertEqual(deploy["spec"]["replicas"], 2)
        container = deploy["spec"]["template"]["spec"]["containers"][0]
        self.assertTrue(container["image"].startswith("cloudflare/cloudflared:"))
        self.assertIn("run", container["args"])
        self.assertEqual(container["env"][0]["name"], "TUNNEL_TOKEN")
        self.assertEqual(
            container["env"][0]["valueFrom"]["secretKeyRef"],
            {"name": "cloudflared-tunnel-token", "key": "TUNNEL_TOKEN"},
        )


if __name__ == "__main__":
    unittest.main()
