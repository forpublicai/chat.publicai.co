#!/usr/bin/env python3
"""Regression tests for Tika Deployment/HPA single replica ownership."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"
TIKA_CHART = CHAT_CHART / "charts" / "tika"


def render_chart(
    chart_dir: Path,
    release_name: str,
    value_files: list[Path] | None = None,
    extra_args: list[str] | None = None,
) -> list[dict]:
    cmd = ["helm", "template", release_name, str(chart_dir)]
    for vf in value_files or []:
        cmd.extend(["-f", str(vf)])
    if extra_args:
        cmd.extend(extra_args)
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


def render_chat_chart(
    env_values_relpath: str, extra_args: list[str] | None = None
) -> list[dict]:
    return render_chart(
        CHAT_CHART,
        "chat",
        [CHAT_CHART / "values.yaml", REPO_ROOT / env_values_relpath],
        extra_args,
    )


def find_resource(docs: list[dict], kind: str, name: str) -> dict | None:
    return next(
        (
            doc
            for doc in docs
            if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
        ),
        None,
    )


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestTikaReplicaOwnership(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_tika_omits_replicas_when_hpa_enabled(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)

                tika_hpa = find_resource(docs, "HorizontalPodAutoscaler", "tika-hpa")
                self.assertIsNotNone(tika_hpa, "Expected tika-hpa to be rendered")
                self.assertEqual(
                    tika_hpa["spec"]["scaleTargetRef"],
                    {"apiVersion": "apps/v1", "kind": "Deployment", "name": "tika"},
                )

                tika_deploy = find_resource(docs, "Deployment", "tika")
                self.assertIsNotNone(tika_deploy, "Expected tika Deployment to be rendered")
                self.assertNotIn(
                    "replicas",
                    tika_deploy["spec"],
                    "tika Deployment must omit spec.replicas when tika-hpa owns scaling",
                )

    def test_hpa_targeted_deployments_never_set_replicas(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                deployments = {
                    doc["metadata"]["name"]: doc
                    for doc in docs
                    if doc.get("kind") == "Deployment"
                }
                for doc in docs:
                    if doc.get("kind") != "HorizontalPodAutoscaler":
                        continue
                    target = doc["spec"]["scaleTargetRef"]
                    if target.get("kind") == "Deployment":
                        deploy = deployments[target["name"]]
                        self.assertNotIn(
                            "replicas",
                            deploy["spec"],
                            f"Deployment/{target['name']} must omit spec.replicas while "
                            f"HPA/{doc['metadata']['name']} is enabled",
                        )

    def test_tika_sets_replicas_when_autoscaling_disabled(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file, override="default"):
                docs = render_chat_chart(
                    env_file, ["--set", "tika.autoscaling.enabled=false"]
                )
                self.assertIsNone(
                    find_resource(docs, "HorizontalPodAutoscaler", "tika-hpa")
                )
                tika_deploy = find_resource(docs, "Deployment", "tika")
                self.assertIsNotNone(tika_deploy)
                self.assertEqual(tika_deploy["spec"].get("replicas"), 1)

            with self.subTest(env=env_file, override="custom_replicas"):
                docs = render_chat_chart(
                    env_file,
                    [
                        "--set",
                        "tika.autoscaling.enabled=false",
                        "--set",
                        "tika.tika.replicas=3",
                    ],
                )
                self.assertIsNone(
                    find_resource(docs, "HorizontalPodAutoscaler", "tika-hpa")
                )
                tika_deploy = find_resource(docs, "Deployment", "tika")
                self.assertIsNotNone(tika_deploy)
                self.assertEqual(tika_deploy["spec"].get("replicas"), 3)

    def test_standalone_tika_subchart_replica_ownership(self):
        enabled_docs = render_chart(TIKA_CHART, "tika")
        self.assertIsNotNone(
            find_resource(enabled_docs, "HorizontalPodAutoscaler", "tika-hpa")
        )
        enabled_deploy = find_resource(enabled_docs, "Deployment", "tika")
        self.assertIsNotNone(enabled_deploy)
        self.assertNotIn("replicas", enabled_deploy["spec"])

        disabled_docs = render_chart(
            TIKA_CHART,
            "tika",
            extra_args=[
                "--set",
                "autoscaling.enabled=false",
                "--set",
                "tika.replicas=2",
            ],
        )
        self.assertIsNone(
            find_resource(disabled_docs, "HorizontalPodAutoscaler", "tika-hpa")
        )
        disabled_deploy = find_resource(disabled_docs, "Deployment", "tika")
        self.assertIsNotNone(disabled_deploy)
        self.assertEqual(disabled_deploy["spec"].get("replicas"), 2)


if __name__ == "__main__":
    unittest.main()
