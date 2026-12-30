#!/usr/bin/env python3
"""Helm rendering tests for the phone-verify gate service and Open WebUI pending overlay."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"


def render_chat_chart(env_values_relpath: str, extra_args: list[str] | None = None) -> list[dict]:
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


def env_map(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestPhoneVerifyHelmChart(unittest.TestCase):
    def test_disabled_by_default_renders_no_phone_verify_workloads(self):
        for env_file, expected_url in (
            ("argo/environments/prod/chat-values.yaml", "https://verify.publicai.co"),
            ("argo/environments/staging/chat-values.yaml", "https://verify.ai-staging.chat"),
        ):
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                self.assertIsNone(find_resource(docs, "Deployment", "phone-verify"))
                self.assertIsNone(find_resource(docs, "Service", "phone-verify-service"))
                self.assertIsNone(find_resource(docs, "ExternalSecret", "phone-verify-secrets"))
                self.assertIsNone(find_resource(docs, "ServiceAccount", "phone-verify-sa"))

                ow = find_resource(docs, "Deployment", "openwebui")
                self.assertIsNotNone(ow)
                ow_env = env_map(ow["spec"]["template"]["spec"]["containers"][0])
                self.assertEqual(ow_env["DEFAULT_USER_ROLE"]["value"], "user")
                self.assertEqual(ow_env["PENDING_USER_OVERLAY_TITLE"]["value"], "Phone Verification Required")
                self.assertIn(expected_url, ow_env["PENDING_USER_OVERLAY_CONTENT"]["value"])

    def test_enabled_renders_hardened_prod_phone_verify_stack(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "phoneVerify.enabled=true",
                "--set-string",
                "open-webui.app.auth.defaultUserRole=pending",
            ],
        )
        sa = find_resource(docs, "ServiceAccount", "phone-verify-sa")
        es = find_resource(docs, "ExternalSecret", "phone-verify-secrets")
        deploy = find_resource(docs, "Deployment", "phone-verify")
        svc = find_resource(docs, "Service", "phone-verify-service")
        pdb = find_resource(docs, "PodDisruptionBudget", "phone-verify-pdb")
        ow = find_resource(docs, "Deployment", "openwebui")

        for res in (sa, es, deploy, svc, pdb, ow):
            self.assertIsNotNone(res)

        self.assertEqual(
            sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"],
            "arn:aws:iam::901779868336:role/prod-PhoneVerify-IRSA-Role",
        )
        self.assertEqual(
            {item["secretKey"] for item in es["spec"]["data"]},
            {
                "TURNSTILE_SITE_KEY",
                "TURNSTILE_SECRET_KEY",
                "PHONE_HASH_PEPPER",
                "SESSION_SECRET",
                "SMS_ORIGINATION_IDENTITY",
            },
        )

        pod_spec = deploy["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["serviceAccountName"], "phone-verify-sa")
        self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"])

        container = pod_spec["containers"][0]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/readyz")
        self.assertEqual(container["livenessProbe"]["httpGet"]["path"], "/healthz")

        pv_env = env_map(container)
        self.assertEqual(pv_env["PUBLIC_BASE_URL"]["value"], "https://verify.publicai.co")
        self.assertEqual(pv_env["DYNAMODB_TABLE"]["value"], "prod-publicai-phone-verify")
        self.assertEqual(pv_env["SMS_CONFIGURATION_SET"]["value"], "prod-publicai-phone-verify-sms")
        self.assertEqual(pv_env["DATABASE_URL"]["valueFrom"]["secretKeyRef"]["name"], "chat-secrets")
        self.assertEqual(pv_env["PHONE_HASH_PEPPER"]["valueFrom"]["secretKeyRef"]["name"], "phone-verify-secrets")

        ow_env = env_map(ow["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(ow_env["DEFAULT_USER_ROLE"]["value"], "pending")


if __name__ == "__main__":
    unittest.main()
