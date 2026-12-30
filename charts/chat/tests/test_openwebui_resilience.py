#!/usr/bin/env python3
"""Regression tests for OpenWebUI startup probes, scheduling headroom, and eviction resilience."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"


def render_chat_chart(
    env_values_relpath: str, extra_args: list[str] | None = None
) -> list[dict]:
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


def parse_cpu_millicores(val: str) -> int:
    text = str(val).strip()
    if text.endswith("m"):
        return int(text[:-1])
    return int(float(text) * 1000)


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestOpenWebUIResilience(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_startup_probe_protects_slow_boot_in_all_environments(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deploy = find_resource(docs, "Deployment", "openwebui")
                self.assertIsNotNone(deploy)
                container = deploy["spec"]["template"]["spec"]["containers"][0]

                startup = container.get("startupProbe")
                self.assertIsNotNone(
                    startup, f"startupProbe must be configured in {env_file}"
                )
                self.assertEqual(startup["httpGet"]["path"], "/health")
                self.assertEqual(startup["httpGet"]["port"], 8080)

                startup_budget_s = startup.get("initialDelaySeconds", 0) + (
                    startup["periodSeconds"] * startup["failureThreshold"]
                )
                self.assertGreaterEqual(
                    startup_budget_s,
                    180,
                    f"startupProbe budget ({startup_budget_s}s) must allow >= 180s for alembic + Python imports",
                )

                liveness = container.get("livenessProbe")
                self.assertIsNotNone(liveness)
                self.assertEqual(
                    liveness["httpGet"]["path"],
                    "/health",
                    "livenessProbe must stay on lightweight /health (never DB-coupled)",
                )
                self.assertGreaterEqual(liveness["failureThreshold"], 5)

    def test_staging_resilience_replicas_pdb_probes_and_scheduling(self):
        docs = render_chat_chart("argo/environments/staging/chat-values.yaml")
        deploy = find_resource(docs, "Deployment", "openwebui")
        self.assertIsNotNone(deploy)
        self.assertEqual(
            deploy["spec"].get("replicas"),
            2,
            "Staging openwebui must run 2 replicas to survive node consolidation without outage",
        )

        pdb = find_resource(docs, "PodDisruptionBudget", "openwebui-pdb")
        self.assertIsNotNone(pdb, "Staging openwebui must render a PodDisruptionBudget")
        self.assertEqual(pdb["spec"].get("minAvailable"), 1)
        self.assertEqual(pdb["spec"]["selector"]["matchLabels"], {"app": "openwebui"})

        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]

        # Readiness probe verifies startup_complete + Postgres + Redis via /ready
        readiness = container.get("readinessProbe")
        self.assertIsNotNone(readiness)
        self.assertEqual(readiness["httpGet"]["path"], "/ready")

        # Immutable semver tag should not require registry check on container restart
        self.assertEqual(container.get("imagePullPolicy"), "IfNotPresent")

        # Graceful ALB drain before SIGTERM
        self.assertGreaterEqual(pod_spec.get("terminationGracePeriodSeconds", 0), 30)
        pre_stop = container.get("lifecycle", {}).get("preStop", {}).get("exec", {})
        self.assertTrue(
            any("sleep" in part for part in pre_stop.get("command", [])),
            "Expected preStop sleep hook for graceful ALB target deregistration",
        )

        # CPU request must exceed leftover capacity (~220m) on ClickHouse's 1500m m5a.large node
        cpu_req = parse_cpu_millicores(container["resources"]["requests"]["cpu"])
        cpu_lim = parse_cpu_millicores(container["resources"]["limits"]["cpu"])
        self.assertGreaterEqual(cpu_req, 250)
        self.assertGreaterEqual(cpu_lim, 1500)

        # Anti-affinity avoids both Lago workers and ClickHouse server
        anti_terms = pod_spec["affinity"]["podAntiAffinity"][
            "preferredDuringSchedulingIgnoredDuringExecution"
        ]
        anti_namespaces = {
            ns
            for term in anti_terms
            for ns in term.get("podAffinityTerm", {}).get("namespaces", [])
        }
        self.assertIn("platform", anti_namespaces)
        self.assertIn("clickstack", anti_namespaces)

        # Replicas spread across distinct nodes
        spread = pod_spec.get("topologySpreadConstraints", [])
        self.assertTrue(
            any(
                c.get("topologyKey") == "kubernetes.io/hostname"
                and c.get("maxSkew") == 1
                and c.get("whenUnsatisfiable") == "DoNotSchedule"
                for c in spread
            )
        )

    def test_pdb_omitted_when_disabled(self):
        docs = render_chat_chart(
            "argo/environments/staging/chat-values.yaml",
            extra_args=["--set", "open-webui.podDisruptionBudget.enabled=false"],
        )
        self.assertIsNone(find_resource(docs, "PodDisruptionBudget", "openwebui-pdb"))


if __name__ == "__main__":
    unittest.main()
