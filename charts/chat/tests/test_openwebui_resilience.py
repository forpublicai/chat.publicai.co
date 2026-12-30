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


def parse_memory_mib(val: str) -> float:
    text = str(val).strip()
    if text.endswith("Gi"):
        return float(text[:-2]) * 1024.0
    if text.endswith("Mi"):
        return float(text[:-2])
    if text.endswith("Ki"):
        return float(text[:-2]) / 1024.0
    return float(text) / (1024.0 * 1024.0)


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

    def test_prod_memory_containment_hpa_placement_anti_disruption_and_isolation(self):
        prod_docs = render_chat_chart("argo/environments/prod/chat-values.yaml")
        deploy = find_resource(prod_docs, "Deployment", "openwebui")
        hpa = find_resource(prod_docs, "HorizontalPodAutoscaler", "openwebui-hpa")
        pdb = find_resource(prod_docs, "PodDisruptionBudget", "openwebui-pdb")
        self.assertIsNotNone(deploy)
        self.assertIsNotNone(hpa)
        self.assertIsNotNone(pdb)
        self.assertEqual(pdb["spec"].get("minAvailable"), 1)

        pod_meta = deploy["spec"]["template"]["metadata"]
        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        mem_req_mib = parse_memory_mib(container["resources"]["requests"]["memory"])
        mem_lim_mib = parse_memory_mib(container["resources"]["limits"]["memory"])

        # Keep 2Gi request so HPA memory scale-out (85% = 1.70GiB) stays active just above the
        # 72h legitimate peak (1.61GiB) without wasting reservations or bloating db-migrations.
        self.assertEqual(mem_req_mib, 2048.0)
        mem_metric = next(
            m for m in hpa["spec"]["metrics"] if m["resource"]["name"] == "memory"
        )
        hpa_scale_out_mib = mem_req_mib * (mem_metric["resource"]["target"]["averageUtilization"] / 100.0)
        self.assertLessEqual(hpa_scale_out_mib, 1800.0)
        self.assertGreaterEqual(hpa_scale_out_mib, 1650.0)

        # Tighten cgroup limit to 3Gi (1.5x limit:request ratio, 1Gi max unreserved burst) so
        # request-triggered runaways OOM-kill inside the container before exhausting an >=8GiB node.
        self.assertEqual(mem_lim_mib, 3072.0)
        self.assertLessEqual(mem_lim_mib / mem_req_mib, 1.5)
        self.assertEqual(parse_cpu_millicores(container["resources"]["requests"]["cpu"]), 250)
        self.assertEqual(parse_cpu_millicores(container["resources"]["limits"]["cpu"]), 1500)

        # Stop Karpenter 30s WhenEmptyOrUnderutilized consolidation churn on prod OpenWebUI pods
        self.assertEqual(
            pod_meta.get("annotations", {}).get("karpenter.sh/do-not-disrupt"),
            "true",
        )

        # Require >=8GiB instances so 3Gi cgroup cap always fires well before node eviction
        node_terms = pod_spec["affinity"]["nodeAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"
        ]["nodeSelectorTerms"]
        self.assertTrue(
            any(
                expr.get("key") == "eks.amazonaws.com/instance-memory"
                and expr.get("operator") == "Gt"
                and expr.get("values") == ["4096"]
                for term in node_terms
                for expr in term.get("matchExpressions", [])
            ),
            "Prod OpenWebUI must require eks.amazonaws.com/instance-memory > 4096",
        )

        # Preserve zero-downtime rollout & hostname spread
        self.assertEqual(
            deploy["spec"]["strategy"],
            {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}},
        )
        spread = pod_spec.get("topologySpreadConstraints", [])
        self.assertTrue(
            any(
                c.get("topologyKey") == "kubernetes.io/hostname"
                and c.get("maxSkew") == 1
                and c.get("whenUnsatisfiable") == "DoNotSchedule"
                for c in spread
            )
        )

        # Soft podAntiAffinity isolates OpenWebUI from heavy/critical workloads without matching DaemonSets
        anti_terms = pod_spec["affinity"]["podAntiAffinity"][
            "preferredDuringSchedulingIgnoredDuringExecution"
        ]
        by_ns: dict[str, list[dict]] = {}
        for term in anti_terms:
            pat = term.get("podAffinityTerm", {})
            for ns in pat.get("namespaces", []):
                by_ns.setdefault(ns, []).append(pat.get("labelSelector", {}))

        self.assertIn("platform", by_ns)
        self.assertIn("clickstack", by_ns)
        self.assertIn("monitoring", by_ns)
        self.assertIn("argocd", by_ns)
        self.assertIn("chat", by_ns)

        # Verify monitoring selectors specifically target prometheus server & loki single-binary (not node-exporter/promtail)
        mon_labels = [sel.get("matchLabels", {}) for sel in by_ns["monitoring"]]
        self.assertIn(
            {"app.kubernetes.io/name": "prometheus", "app.kubernetes.io/component": "server"},
            mon_labels,
        )
        self.assertIn(
            {"app.kubernetes.io/name": "loki", "app.kubernetes.io/component": "single-binary"},
            mon_labels,
        )

        # Staging remains lean and isolated from prod sizing, nodeAffinity, and do-not-disrupt overrides
        stg_docs = render_chat_chart("argo/environments/staging/chat-values.yaml")
        stg_deploy = find_resource(stg_docs, "Deployment", "openwebui")
        self.assertIsNotNone(stg_deploy)
        stg_tpl = stg_deploy["spec"]["template"]
        stg_res = stg_tpl["spec"]["containers"][0]["resources"]
        self.assertEqual(stg_res["requests"]["memory"], "1Gi")
        self.assertEqual(stg_res["limits"]["memory"], "2Gi")
        self.assertNotIn("annotations", stg_tpl["metadata"])
        self.assertNotIn("nodeAffinity", stg_tpl["spec"]["affinity"])


if __name__ == "__main__":
    unittest.main()
