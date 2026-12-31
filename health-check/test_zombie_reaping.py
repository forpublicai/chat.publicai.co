#!/usr/bin/env python3
"""Regression tests for health-check zombie process reaping (K8s + Dockerfile)."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORM_CHART = REPO_ROOT / "charts" / "platform"
DOCKERFILE = REPO_ROOT / "health-check" / "Dockerfile"


def _render_platform(env: str | None = None, extra_args: list[str] | None = None) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "platform",
        str(PLATFORM_CHART),
        "-f",
        str(PLATFORM_CHART / "values.yaml"),
    ]
    if env is not None:
        cmd.extend(["-f", str(REPO_ROOT / "argo" / "environments" / env / "platform-values.yaml")])
    if extra_args:
        cmd.extend(extra_args)
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


class TestHealthCheckZombieReaping(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_platform_e2e_enables_share_process_namespace_and_prober_does_not(self) -> None:
        cases = [
            ("prod", "prod", None),
            (
                "staging-enabled",
                "staging",
                ["--set", "healthcheck.enabled=true", "--set", "healthcheck.platformE2E.enabled=true"],
            ),
        ]
        for label, env, extra_args in cases:
            with self.subTest(case=label):
                docs = _render_platform(env, extra_args)
                e2e_deploy = next(
                    (
                        d
                        for d in docs
                        if d.get("kind") == "Deployment"
                        and d.get("metadata", {}).get("name") == "platform-e2e"
                    ),
                    None,
                )
                self.assertIsNotNone(e2e_deploy, f"Expected Deployment/platform-e2e for {label}")
                e2e_pod_spec = e2e_deploy["spec"]["template"]["spec"]
                self.assertIs(
                    e2e_pod_spec.get("shareProcessNamespace"),
                    True,
                    "platform-e2e Deployment must enable shareProcessNamespace so pause reaps Playwright zombies",
                )

                prober_deploy = next(
                    (
                        d
                        for d in docs
                        if d.get("kind") == "Deployment"
                        and d.get("metadata", {}).get("name") == "health-check"
                    ),
                    None,
                )
                self.assertIsNotNone(prober_deploy, f"Expected Deployment/health-check for {label}")
                prober_pod_spec = prober_deploy["spec"]["template"]["spec"]
                self.assertNotEqual(
                    prober_pod_spec.get("shareProcessNamespace"),
                    True,
                    "Non-browser health-check prober must not enable shareProcessNamespace",
                )

    def test_dockerfile_uses_tini_subreaper_entrypoint(self) -> None:
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertRegex(text, r"apt-get install[\s\S]*\btini\b")
        self.assertIn('ENTRYPOINT ["/usr/bin/tini", "-s", "--"]', text)
        self.assertIn('CMD ["python", "-u", "main.py"]', text)
        self.assertLess(
            text.index('ENTRYPOINT ["/usr/bin/tini", "-s", "--"]'),
            text.index('CMD ["python", "-u", "main.py"]'),
        )


if __name__ == "__main__":
    unittest.main()
