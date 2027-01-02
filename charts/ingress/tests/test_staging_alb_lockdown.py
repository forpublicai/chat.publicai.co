#!/usr/bin/env python3
"""Regression tests ensuring all staging ALBs (public-group, api-group, admin-group) are locked down to 127.0.0.1/32."""

import ipaddress
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
INGRESS_CHART = REPO_ROOT / "charts" / "ingress"
STAGING_VALUES = REPO_ROOT / "argo" / "environments" / "staging" / "ingress-values.yaml"

EXPECTED_PUBLIC_GROUP_ENABLED = {
    "web-public-ingress",
    "status-public-ingress",
    "zuplo-portal-ingress",
    "listmonk-public-ingress",
    "chatwoot-public-ingress",
}

EXPECTED_API_GROUP_ENABLED = {
    "litellm-public-ingress",
    "lago-api-ingress",
    "zuplo-api-ingress",
    "zuplo-mcp-ingress",
}

EXPECTED_ADMIN_GROUP_ENABLED = {
    "litellm-admin-ingress",
    "lago-public-ingress",
    "argo-ingress",
    "grafana-ingress",
    "prometheus-ingress",
    "clickstack-ingress",
    "listmonk-admin-ingress",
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
        str(STAGING_VALUES),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc and doc.get("kind") == "Ingress"]


class TestStagingAlbLockdown(unittest.TestCase):
    def test_rendered_staging_public_and_api_groups_locked_down_to_loopback_cidr(self):
        docs = render_staging_ingresses()
        self.assertEqual(len(docs), 16)

        public_ingresses = [
            d
            for d in docs
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "public-group"
        ]
        self.assertEqual(
            {d["metadata"]["name"] for d in public_ingresses},
            EXPECTED_PUBLIC_GROUP_ENABLED,
        )

        api_ingresses = [
            d
            for d in docs
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "api-group"
        ]
        self.assertEqual(
            {d["metadata"]["name"] for d in api_ingresses},
            EXPECTED_API_GROUP_ENABLED,
        )

        admin_ingresses = [
            d
            for d in docs
            if d["metadata"]["annotations"].get("alb.ingress.kubernetes.io/group.name") == "admin-group"
        ]
        self.assertEqual(
            {d["metadata"]["name"] for d in admin_ingresses},
            EXPECTED_ADMIN_GROUP_ENABLED,
        )

        for doc in public_ingresses + api_ingresses + admin_ingresses:
            name = doc["metadata"]["name"]
            ann = doc["metadata"]["annotations"]
            group = ann.get("alb.ingress.kubernetes.io/group.name")
            expected_scheme = "internal" if group == "admin-group" else "internet-facing"
            self.assertEqual(
                ann.get("alb.ingress.kubernetes.io/scheme"),
                expected_scheme,
                f"Staging ingress {name} should keep scheme={expected_scheme} to avoid recreating the ALB",
            )
            cidrs_raw = ann.get("alb.ingress.kubernetes.io/inbound-cidrs")
            self.assertEqual(
                cidrs_raw,
                "127.0.0.1/32",
                f"Staging ingress {name} must restrict inbound-cidrs to 127.0.0.1/32 during lockdown",
            )
            parsed = [ipaddress.IPv4Network(c.strip()) for c in cidrs_raw.split(",")]
            self.assertEqual(parsed, [ipaddress.IPv4Network("127.0.0.1/32")])

    def test_no_staging_ingress_allows_public_access(self):
        raw_values = yaml.safe_load(STAGING_VALUES.read_text())
        for ing in raw_values["ingresses"]:
            name = ing["name"]
            ann = ing.get("annotations", {})
            group = ann.get("alb.ingress.kubernetes.io/group.name")
            cidrs_raw = ann.get("alb.ingress.kubernetes.io/inbound-cidrs")
            self.assertTrue(
                cidrs_raw,
                f"Staging ingress {name} ({group}) must explicitly set alb.ingress.kubernetes.io/inbound-cidrs",
            )
            if group in ("public-group", "api-group"):
                self.assertEqual(
                    cidrs_raw,
                    "127.0.0.1/32",
                    f"Staging {group} ingress {name} (including disabled entries) must use inbound-cidrs=127.0.0.1/32",
                )
            elif group == "admin-group":
                self.assertEqual(ann.get("alb.ingress.kubernetes.io/scheme"), "internal")
                self.assertEqual(
                    cidrs_raw,
                    "127.0.0.1/32",
                    f"Staging {group} ingress {name} must use inbound-cidrs=127.0.0.1/32 during lockdown",
                )
            else:
                self.fail(f"Unexpected IngressGroup {group!r} on staging ingress {name}")


if __name__ == "__main__":
    unittest.main()
