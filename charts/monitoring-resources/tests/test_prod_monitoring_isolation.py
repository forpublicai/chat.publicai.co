from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PROD_ENV = REPO_ROOT / "argo/environments/prod"


def _load_prod(filename: str) -> dict:
    return yaml.safe_load((PROD_ENV / filename).read_text(encoding="utf-8"))


def _helm_repo_exists(repo_name: str) -> bool:
    if not shutil.which("helm"):
        return False
    res = subprocess.run(
        ["helm", "repo", "list", "-o", "yaml"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return False
    repos = yaml.safe_load(res.stdout) or []
    return any(isinstance(r, dict) and r.get("name") == repo_name for r in repos)


def _render_upstream_chart(
    release: str, chart: str, version: str, values_file: str
) -> list[dict]:
    res = subprocess.run(
        [
            "helm",
            "template",
            release,
            chart,
            "--version",
            version,
            "-f",
            str(PROD_ENV / values_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


def _find_doc(docs: list[dict], kind: str, name: str) -> dict:
    for doc in docs:
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"{kind}/{name} not found in rendered manifests")


class TestProdMonitoringIsolation(unittest.TestCase):
    def _assert_repels_bursty_workloads(self, pod_anti_affinity: dict) -> None:
        required = pod_anti_affinity.get(
            "requiredDuringSchedulingIgnoredDuringExecution", []
        )
        pairs = [
            (
                tuple(sorted(term.get("namespaces", []))),
                term.get("labelSelector", {}).get("matchLabels", {}),
                term.get("topologyKey"),
            )
            for term in required
        ]
        self.assertIn(
            (("chat",), {"app": "openwebui"}, "kubernetes.io/hostname"),
            pairs,
            "Stateful monitoring RWO-PVC workloads must hard-repel chat/openwebui",
        )
        self.assertIn(
            (
                ("platform",),
                {"io.lago.service": "platform-billing-worker"},
                "kubernetes.io/hostname",
            ),
            pairs,
            "Stateful monitoring RWO-PVC workloads must hard-repel platform/platform-billing-worker",
        )

    def _assert_soft_spread(
        self, pod_anti_affinity: dict, expected_peers: list[dict[str, str]]
    ) -> None:
        preferred = pod_anti_affinity.get(
            "preferredDuringSchedulingIgnoredDuringExecution", []
        )
        found = [
            (
                term.get("weight"),
                tuple(sorted(term.get("podAffinityTerm", {}).get("namespaces", []))),
                term.get("podAffinityTerm", {})
                .get("labelSelector", {})
                .get("matchLabels", {}),
                term.get("podAffinityTerm", {}).get("topologyKey"),
            )
            for term in preferred
        ]
        for peer_labels in expected_peers:
            self.assertIn(
                (100, ("monitoring",), peer_labels, "kubernetes.io/hostname"),
                found,
            )

    def test_prometheus_memory_reservation_and_isolation(self) -> None:
        values = _load_prod("prometheus-values.yaml")
        server = values["server"]
        self.assertEqual(server["resources"]["requests"]["memory"], "3Gi")
        self.assertEqual(server["resources"]["limits"]["memory"], "3Gi")
        paa = server["affinity"]["podAntiAffinity"]
        self._assert_repels_bursty_workloads(paa)
        self._assert_soft_spread(
            paa,
            [
                {
                    "app.kubernetes.io/name": "loki",
                    "app.kubernetes.io/component": "single-binary",
                },
                {"app.kubernetes.io/name": "grafana"},
            ],
        )

    def test_loki_memory_reservation_and_isolation(self) -> None:
        values = _load_prod("loki-values.yaml")
        sb = values["singleBinary"]
        self.assertEqual(sb["resources"]["requests"]["memory"], "512Mi")
        self.assertEqual(sb["resources"]["limits"]["memory"], "1Gi")
        paa = sb["affinity"]["podAntiAffinity"]
        self._assert_repels_bursty_workloads(paa)
        self._assert_soft_spread(
            paa,
            [
                {
                    "app.kubernetes.io/name": "prometheus",
                    "app.kubernetes.io/component": "server",
                },
                {"app.kubernetes.io/name": "grafana"},
            ],
        )
        # Preserve upstream single-binary self anti-affinity term
        required_labels = [
            term.get("labelSelector", {}).get("matchLabels", {})
            for term in paa["requiredDuringSchedulingIgnoredDuringExecution"]
        ]
        self.assertTrue(
            any(
                lbl.get("app.kubernetes.io/component") == "single-binary"
                for lbl in required_labels
            ),
            "Loki singleBinary self anti-affinity must be preserved",
        )

    def test_grafana_isolation(self) -> None:
        values = _load_prod("grafana-values.yaml")
        self.assertEqual(values["deploymentStrategy"]["type"], "Recreate")
        paa = values["affinity"]["podAntiAffinity"]
        self._assert_repels_bursty_workloads(paa)
        self._assert_soft_spread(
            paa,
            [
                {
                    "app.kubernetes.io/name": "prometheus",
                    "app.kubernetes.io/component": "server",
                },
                {
                    "app.kubernetes.io/name": "loki",
                    "app.kubernetes.io/component": "single-binary",
                },
            ],
        )

    def test_rendered_upstream_charts_contain_valid_affinity_and_resources(self) -> None:
        if not (
            _helm_repo_exists("prometheus-community") and _helm_repo_exists("grafana")
        ):
            self.skipTest("prometheus-community / grafana helm repos not cached locally")

        prom_docs = _render_upstream_chart(
            "prometheus",
            "prometheus-community/prometheus",
            "29.17.0",
            "prometheus-values.yaml",
        )
        prom_deploy = _find_doc(prom_docs, "Deployment", "prometheus-server")
        prom_spec = prom_deploy["spec"]["template"]["spec"]
        self.assertEqual(
            prom_spec["containers"][0]["resources"]["requests"]["memory"], "3Gi"
        )
        self.assertEqual(
            prom_spec["containers"][0]["resources"]["limits"]["memory"], "3Gi"
        )
        self._assert_repels_bursty_workloads(
            prom_spec["affinity"]["podAntiAffinity"]
        )

        loki_docs = _render_upstream_chart(
            "loki", "grafana/loki", "7.0.0", "loki-values.yaml"
        )
        loki_sts = _find_doc(loki_docs, "StatefulSet", "loki")
        loki_spec = loki_sts["spec"]["template"]["spec"]
        loki_ctr = next(c for c in loki_spec["containers"] if c["name"] == "loki")
        self.assertEqual(loki_ctr["resources"]["requests"]["memory"], "512Mi")
        loki_paa = loki_spec["affinity"]["podAntiAffinity"]
        self._assert_repels_bursty_workloads(loki_paa)
        # Ensure Loki tpl expansion resolved {{ include "loki.name" . }} and {{ .Release.Name }}
        self_term = next(
            t
            for t in loki_paa["requiredDuringSchedulingIgnoredDuringExecution"]
            if t.get("labelSelector", {})
            .get("matchLabels", {})
            .get("app.kubernetes.io/component")
            == "single-binary"
        )
        self.assertEqual(
            self_term["labelSelector"]["matchLabels"],
            {
                "app.kubernetes.io/component": "single-binary",
                "app.kubernetes.io/name": "loki",
                "app.kubernetes.io/instance": "loki",
            },
        )

        graf_docs = _render_upstream_chart(
            "grafana", "grafana/grafana", "10.5.15", "grafana-values.yaml"
        )
        graf_deploy = _find_doc(graf_docs, "Deployment", "grafana")
        graf_spec = graf_deploy["spec"]["template"]["spec"]
        self._assert_repels_bursty_workloads(
            graf_spec["affinity"]["podAntiAffinity"]
        )


if __name__ == "__main__":
    unittest.main()
