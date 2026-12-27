from __future__ import annotations

from pathlib import Path
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_values(env: str) -> dict:
    path = REPO_ROOT / f"argo/environments/{env}/clickstack-values.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _find_additional_manifest(values: dict, kind: str, name: str) -> dict:
    for manifest in values.get("additionalManifests", []):
        if (
            isinstance(manifest, dict)
            and manifest.get("kind") == kind
            and manifest.get("metadata", {}).get("name") == name
        ):
            return manifest
    raise AssertionError(f"{kind}/{name} not found in additionalManifests")


class TestClickStackStorageConfig(unittest.TestCase):
    def test_pvc_sizing_keeps_prod_and_staging_separate(self) -> None:
        prod = _load_values("prod")
        staging = _load_values("staging")

        prod_storage = prod["clickhouse"]["cluster"]["spec"]["dataVolumeClaimSpec"][
            "resources"
        ]["requests"]["storage"]
        staging_storage = staging["clickhouse"]["cluster"]["spec"][
            "dataVolumeClaimSpec"
        ]["resources"]["requests"]["storage"]

        self.assertEqual(prod_storage, "200Gi")
        self.assertEqual(staging_storage, "20Gi")

    def test_bounded_otel_retention_and_collector_rollout(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                cfg = values["clickstack"]["config"]
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_TABLES_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_LOGS_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_TRACES_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_METRICS_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_SESSIONS_TTL"], "14d")
                self.assertEqual(
                    cfg["HYPERDX_OTEL_EXPORTER_RECONCILE_TABLE_TTL"], "true"
                )

                annotations = values["otel-collector"].get("podAnnotations", {})
                self.assertIn("clickstack.publicai.co/ttl-config-rev", annotations)

    def test_clickhouse_logger_and_keep_free_space_guardrails(self) -> None:
        expected_reserve = {
            "prod": 2147483648,
            "staging": 1073741824,
        }
        for env, min_bytes in expected_reserve.items():
            with self.subTest(env=env):
                values = _load_values(env)
                settings = values["clickhouse"]["cluster"]["spec"]["settings"]

                logger = settings["logger"]
                self.assertEqual(logger["level"], "warning")
                self.assertIs(logger["logToFile"], False)

                reserve = settings["extraConfig"]["storage_configuration"]["disks"][
                    "default"
                ]["keep_free_space_bytes"]
                self.assertGreaterEqual(reserve, min_bytes)

    def test_metrics_ts_ttl_reconciles_samples_and_tags(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                cronjob = _find_additional_manifest(
                    values, "CronJob", "clickstack-metrics-ts-ttl"
                )
                self.assertEqual(cronjob["spec"]["schedule"], "15 */6 * * *")

                container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"][
                    "containers"
                ][0]
                script = container["command"][-1]
                self.assertIn(".inner_id.samples.%", script)
                self.assertIn("MODIFY TTL toDateTime(timestamp) + INTERVAL 14 DAY", script)
                self.assertIn(".inner_id.tags.%", script)
                self.assertIn(
                    "MODIFY TTL toDateTime(coalesce(max_time, toDateTime64('2099-01-01 00:00:00', 3))) + INTERVAL 15 DAY",
                    script,
                )

    def test_prod_check_alerts_disables_ephemeral_otel_metrics(self) -> None:
        prod = _load_values("prod")
        cronjob = _find_additional_manifest(prod, "CronJob", "clickstack-check-alerts")
        container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"][
            "containers"
        ][0]
        env_map = {
            item["name"]: item.get("value")
            for item in container.get("env", [])
            if isinstance(item, dict) and "name" in item
        }
        self.assertEqual(env_map.get("OTEL_METRICS_EXPORTER"), "none")


if __name__ == "__main__":
    unittest.main()
