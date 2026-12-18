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


if __name__ == "__main__":
    unittest.main()
