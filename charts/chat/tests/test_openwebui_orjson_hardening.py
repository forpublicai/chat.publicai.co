#!/usr/bin/env python3
"""Regression tests for OpenWebUI ENABLE_ORJSON hardening in the chat Helm chart."""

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
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


def env_map(container: dict) -> dict[str, str | None]:
    return {entry["name"]: entry.get("value") for entry in container.get("env", [])}


class TestOpenWebUIOrjsonHardening(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/prod/chat-values.yaml",
        "argo/environments/staging/chat-values.yaml",
    ]

    def test_enable_orjson_disabled_by_default_in_all_environments(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)
                ow_deploy = next(
                    d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "openwebui"
                )
                ow_env = env_map(ow_deploy["spec"]["template"]["spec"]["containers"][0])
                self.assertEqual(
                    ow_env.get("ENABLE_ORJSON"),
                    "false",
                    f"ENABLE_ORJSON must be 'false' in {env_file} to mitigate orjson heap corruption",
                )

    def test_enable_orjson_override_respected(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=["--set-string", "open-webui.app.enableOrjson=true"],
        )
        ow_deploy = next(
            d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "openwebui"
        )
        ow_env = env_map(ow_deploy["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(ow_env.get("ENABLE_ORJSON"), "true")


if __name__ == "__main__":
    unittest.main()
