#!/usr/bin/env python3
"""Regression tests ensuring staging admin-group ingresses use a private internal ALB."""

import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"

EXPECTED_STAGING_ADMIN_INGRESSES = {
    ("argocd", "argo-ingress"): "argo.ai-staging.chat",
    ("monitoring", "grafana-ingress"): "grafana.ai-staging.chat",
    ("monitoring", "prometheus-ingress"): "prometheus.ai-staging.chat",
    ("clickstack", "clickstack-ingress"): "clickstack.ai-staging.chat",
    ("platform", "litellm-admin-ingress"): "litellm.ai-staging.chat",
    ("platform", "lago-public-ingress"): "lago.ai-staging.chat",
    ("listmonk", "listmonk-admin-ingress"): "listmonk.ai-staging.chat",
}


def render_staging_ingresses() -> list[dict]:
    cmd = [
        "helm",
        "template",
        "ingress",
        str(INGRESS_CHART),
        "-f",
        str(INGRESS_CHART / "values.yaml"),
        "-f",
        str(REPO_ROOT / "argo/environments/staging/ingress-values.yaml"),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc and doc.get("kind") == "Ingress"]


class TestStagingAdminGroupPrivate(unittest.TestCase):
    def test_all_staging_admin_group_ingresses_are_internal(self):
        docs = render_staging_ingresses()
        admin_ingresses = {}

        for doc in docs:
            ns = doc["metadata"]["namespace"]
            name = doc["metadata"]["name"]
            ann = doc["metadata"]["annotations"]
            group = ann.get("alb.ingress.kubernetes.io/group.name")
            scheme = ann.get("alb.ingress.kubernetes.io/scheme")

            if group == "admin-group":
                admin_ingresses[(ns, name)] = doc["spec"]["rules"][0]["host"]
                self.assertEqual(
                    scheme,
                    "internal",
                    f"Staging admin-group ingress {ns}/{name} must use scheme=internal (got {scheme!r})",
                )
                self.assertEqual(
                    ann.get("alb.ingress.kubernetes.io/inbound-cidrs"),
                    "127.0.0.1/32",
                    f"Staging admin-group ingress {ns}/{name} must restrict inbound-cidrs to 127.0.0.1/32 during lockdown",
                )
            elif group in ("public-group", "api-group"):
                self.assertEqual(
                    scheme,
                    "internet-facing",
                    f"Staging {group} ingress {ns}/{name} should remain internet-facing (got {scheme!r})",
                )

        self.assertEqual(admin_ingresses, EXPECTED_STAGING_ADMIN_INGRESSES)


if __name__ == "__main__":
    unittest.main()
