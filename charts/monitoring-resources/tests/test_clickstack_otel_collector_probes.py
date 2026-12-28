from __future__ import annotations

from pathlib import Path
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_values(env: str) -> dict:
    path = REPO_ROOT / f"argo/environments/{env}/clickstack-values.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class TestClickStackOtelCollectorStartup(unittest.TestCase):
    def test_startup_liveness_readiness_probes_configured(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                collector = values["otel-collector"]

                startup = collector["startupProbe"]
                self.assertEqual(startup["httpGet"], {"path": "/", "port": 13133})
                self.assertGreaterEqual(startup["initialDelaySeconds"], 5)
                self.assertGreaterEqual(startup["periodSeconds"], 5)
                self.assertGreaterEqual(startup["timeoutSeconds"], 3)
                budget = (
                    startup["initialDelaySeconds"]
                    + startup["periodSeconds"] * startup["failureThreshold"]
                )
                self.assertGreaterEqual(budget, 180)
                self.assertLessEqual(budget, 450)

                for probe_name in ("livenessProbe", "readinessProbe"):
                    probe = collector[probe_name]
                    self.assertEqual(probe["httpGet"], {"path": "/", "port": 13133})
                    self.assertNotIn("initialDelaySeconds", probe)
                    self.assertGreaterEqual(probe["periodSeconds"], 10)
                    self.assertGreaterEqual(probe["timeoutSeconds"], 3)
                    self.assertGreaterEqual(probe["failureThreshold"], 3)

    def test_wait_for_clickhouse_init_container_configured(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                init_containers = values["otel-collector"]["initContainers"]
                self.assertIsInstance(init_containers, list)
                by_name = {c["name"]: c for c in init_containers}
                self.assertIn("wait-for-clickhouse", by_name)

                init = by_name["wait-for-clickhouse"]
                self.assertIn(".Values.image.repository", init["image"])
                self.assertIn(".Values.image.tag", init["image"])

                env_from = init.get("envFrom", [])
                self.assertIn(
                    {"configMapRef": {"name": "clickstack-config"}},
                    env_from,
                )
                for entry in env_from:
                    self.assertNotIn("secretRef", entry)

                script = init["command"][-1]
                self.assertIn(":8123/ping", script)
                self.assertIn("nc -z -w 3", script)
                self.assertIn("clickstack-clickhouse-clickhouse-headless:9000", script)

                resources = init["resources"]
                self.assertIn("requests", resources)
                self.assertIn("limits", resources)


if __name__ == "__main__":
    unittest.main()
