"""Helm template tests for LiteLLM Prometheus pod scrape annotations.

When ``require_auth_for_metrics_endpoint`` is enabled (the default), LiteLLM's
``/metrics`` endpoint rejects unauthenticated requests with HTTP 401 and emits
auth exception logs/traces. Prometheus and ClickStack scrape ``/metrics`` with
Bearer authentication via dedicated ``litellm`` scrape jobs, so the pod
template must not advertise unauthenticated ``prometheus.io/scrape`` annotations
that trigger Prometheus's generic ``kubernetes-pods`` auto-discovery job.
"""

from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[5]
PLATFORM_CHART_DIR = REPO_ROOT / "charts/platform"


def _render_platform(env: str, extra_args: list[str] | None = None) -> list[dict]:
    values_file = REPO_ROOT / f"argo/environments/{env}/platform-values.yaml"
    cmd = [
        "helm",
        "template",
        "platform",
        str(PLATFORM_CHART_DIR),
        "-f",
        str(values_file),
    ]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict)]


def _extract_litellm_objects(docs: list[dict]) -> tuple[dict, dict]:
    litellm_cm = next(
        d
        for d in docs
        if d.get("kind") == "ConfigMap"
        and d.get("metadata", {}).get("name") == "litellm-config"
    )
    litellm_deploy = next(
        d
        for d in docs
        if d.get("kind") == "Deployment"
        and d.get("metadata", {}).get("name") == "litellm"
    )
    return litellm_cm, litellm_deploy


class TestPrometheusScrapeAnnotations(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_auth_required_omits_unauthenticated_pod_scrape_annotations(self) -> None:
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                litellm_cm, litellm_deploy = _extract_litellm_objects(
                    _render_platform(env)
                )
                config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
                litellm_settings = config["litellm_settings"]

                self.assertTrue(litellm_settings["require_auth_for_metrics_endpoint"])
                self.assertIn("prometheus", litellm_settings["callbacks"])

                annotations = litellm_deploy["spec"]["template"]["metadata"][
                    "annotations"
                ]
                self.assertNotIn("prometheus.io/scrape", annotations)
                self.assertNotIn("prometheus.io/port", annotations)
                self.assertNotIn("prometheus.io/path", annotations)

    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_unauthenticated_metrics_keeps_pod_scrape_annotations(self) -> None:
        litellm_cm, litellm_deploy = _extract_litellm_objects(
            _render_platform(
                "staging",
                [
                    "--set",
                    "litellm.config.litellm_settings.require_auth_for_metrics_endpoint=false",
                ],
            )
        )
        config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
        litellm_settings = config["litellm_settings"]

        self.assertFalse(litellm_settings["require_auth_for_metrics_endpoint"])
        self.assertIn("prometheus", litellm_settings["callbacks"])

        annotations = litellm_deploy["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(annotations.get("prometheus.io/scrape"), "true")
        self.assertEqual(annotations.get("prometheus.io/port"), "4000")
        self.assertEqual(annotations.get("prometheus.io/path"), "/metrics")

    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_prometheus_disabled_omits_annotations_even_when_auth_disabled(self) -> None:
        litellm_cm, litellm_deploy = _extract_litellm_objects(
            _render_platform(
                "staging",
                [
                    "--set",
                    "litellm.prometheus.enabled=false",
                    "--set",
                    "litellm.config.litellm_settings.require_auth_for_metrics_endpoint=false",
                ],
            )
        )
        config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
        self.assertNotIn("prometheus", config["litellm_settings"]["callbacks"])

        annotations = litellm_deploy["spec"]["template"]["metadata"]["annotations"]
        self.assertNotIn("prometheus.io/scrape", annotations)
        self.assertNotIn("prometheus.io/port", annotations)
        self.assertNotIn("prometheus.io/path", annotations)

    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_prometheus_exclude_labels_rendered_before_callbacks(self) -> None:
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                litellm_cm, _ = _extract_litellm_objects(_render_platform(env))
                raw_yaml = litellm_cm["data"]["config.yaml"]
                config = yaml.safe_load(raw_yaml)
                litellm_settings = config["litellm_settings"]

                self.assertEqual(
                    litellm_settings.get("prometheus_exclude_labels"),
                    ["client_ip"],
                )
                # LiteLLM processes litellm_settings in YAML key order and initializes
                # PrometheusLogger when it reaches `callbacks`, so `prometheus_exclude_labels`
                # must appear strictly before `callbacks`.
                keys = list(litellm_settings.keys())
                self.assertLess(
                    keys.index("prometheus_exclude_labels"),
                    keys.index("callbacks"),
                )

    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_prometheus_exclude_labels_can_be_cleared(self) -> None:
        for extra_args in (
            [
                "--set-json",
                "litellm.config.litellm_settings.prometheus_exclude_labels=[]",
            ],
            [
                "--set",
                "litellm.config.litellm_settings.prometheus_exclude_labels={}",
            ],
        ):
            with self.subTest(extra_args=extra_args):
                litellm_cm, _ = _extract_litellm_objects(
                    _render_platform("staging", extra_args)
                )
                config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
                self.assertNotIn(
                    "prometheus_exclude_labels", config["litellm_settings"]
                )


class TestClickStackOtelCollectorConfig(unittest.TestCase):
    def _load_custom_config(self, env: str) -> dict:
        values_file = REPO_ROOT / f"argo/environments/{env}/clickstack-values.yaml"
        values = yaml.safe_load(values_file.read_text(encoding="utf-8"))
        return yaml.safe_load(values["global"]["otelCollector"]["customConfig"])

    def test_all_pipelines_use_custom_memory_limiter_and_grpc_size_limit(self) -> None:
        expected_pipelines = {
            "traces",
            "metrics",
            "metrics/promql",
            "logs/out-default",
            "logs/out-rrweb",
            "metrics/infra_and_apps",
        }
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                cfg = self._load_custom_config(env)
                grpc_cfg = cfg["receivers"]["otlp/hyperdx"]["protocols"]["grpc"]
                self.assertGreaterEqual(grpc_cfg["max_recv_msg_size_mib"], 16)

                ml = cfg["processors"]["memory_limiter/custom"]
                self.assertEqual(ml["check_interval"], "1s")
                self.assertEqual(ml["limit_percentage"], 75)
                self.assertEqual(ml["spike_limit_percentage"], 15)

                pipelines = cfg["service"]["pipelines"]
                self.assertTrue(expected_pipelines.issubset(pipelines.keys()))
                for name, pipeline in pipelines.items():
                    procs = pipeline.get("processors", [])
                    self.assertIn(
                        "memory_limiter/custom",
                        procs,
                        f"{env} pipeline {name} must use memory_limiter/custom",
                    )
                    self.assertNotIn(
                        "memory_limiter",
                        procs,
                        f"{env} pipeline {name} must not use built-in memory_limiter",
                    )

                # Privacy and noise-filtering guardrails must remain intact
                strip_stmts = cfg["processors"]["transform/strip_prompts"][
                    "trace_statements"
                ][0]["statements"]
                self.assertIn(
                    'delete_key(attributes, "db.statement") where attributes["db.system"] == "redis"',
                    strip_stmts,
                )
                self.assertIn("truncate_all(attributes, 2048)", strip_stmts)
                filter_cfg = cfg["processors"]["filter/drop_health_probes"]
                self.assertIn(
                    'IsMatch(name, "^HTTP /ws websocket (receive|send)$")',
                    filter_cfg["traces"]["span"],
                )
                self.assertTrue(
                    all(
                        "severity_number < 17" in rule
                        for rule in filter_cfg["logs"]["log_record"]
                    )
                )

    def test_prod_omits_broken_scrape_targets(self) -> None:
        cfg = self._load_custom_config("prod")
        jobs = {
            j["job_name"]
            for j in cfg["receivers"]["prometheus/publicai"]["config"]["scrape_configs"]
        }
        self.assertNotIn("searxng", jobs)
        self.assertIn("model-list", jobs)
        self.assertIn("litellm", jobs)
        self.assertIn("health-check", jobs)
        self.assertIn("status-page", jobs)

        prod_platform = yaml.safe_load(
            (REPO_ROOT / "argo/environments/prod/platform-values.yaml").read_text(
                encoding="utf-8"
            )
        )
        base_platform = yaml.safe_load(
            (REPO_ROOT / "charts/platform/values.yaml").read_text(encoding="utf-8")
        )
        self.assertTrue(prod_platform["modellist"]["enabled"])
        effective_tag = (prod_platform["modellist"].get("image") or {}).get("tag") or base_platform["modellist"]["image"]["tag"]
        self.assertNotEqual(effective_tag, "sha-4f8522c")

    def test_staging_omits_disabled_model_list_scrape_target(self) -> None:
        cfg = self._load_custom_config("staging")
        jobs = {
            j["job_name"]
            for j in cfg["receivers"]["prometheus/publicai"]["config"]["scrape_configs"]
        }
        self.assertNotIn("model-list", jobs)
        self.assertIn("litellm", jobs)
        self.assertIn("searxng", jobs)

        staging_prom = yaml.safe_load(
            (REPO_ROOT / "argo/environments/staging/prometheus-values.yaml").read_text(
                encoding="utf-8"
            )
        )
        prom_jobs = {
            j["job_name"]
            for j in yaml.safe_load(staging_prom["extraScrapeConfigs"])
        }
        self.assertNotIn("model-list", prom_jobs)


if __name__ == "__main__":
    unittest.main()
