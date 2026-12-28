"""Helm template tests for per-environment model and credential scoping.

Staging intentionally serves a reduced model set (``swiss-ai/apertus-v1.5-70b`` and
``BSC-LT/ALIA-40b-instruct``) and trims ``secrets.providerApiKeys`` accordingly, so the
rendered ``litellm-secrets`` ExternalSecret and the litellm container env must not carry
credentials for models the environment does not route. Production keeps the full set.
"""

from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[5]
PLATFORM_CHART_DIR = REPO_ROOT / "charts/platform"

STAGING_MODEL_GROUPS = {
    "swiss-ai/apertus-v1.5-70b",
    "BSC-LT/ALIA-40b-instruct",
}

# Provider credentials staging must not carry any more (models are prod-only there).
STAGING_ABSENT_KEYS = {
    "MISTRAL_API_KEY",
    "SCALEWAY_API_KEY",
    "OPENROUTER_API_KEY",
    "BIELIK_API_KEY",
    "CSCS_API_KEY",
    "SEALION_API_KEY",
    "VLLM_API_KEY_INTEL",
    "FEATHERLESS_API_KEY",
    "HF_TOKEN",
    "SWISSCOM_API_KEY",
}

# Credentials the surviving staging groups (and enabled pass-through endpoints) still need.
STAGING_REQUIRED_KEYS = {
    "INFOMANIAK_API_KEY",
    "PHOENIQS_API_KEY",
    "JUELICH_API_KEY",
    "NEXBIT_API_KEY",
    "IMPOSSIBL_API_KEY",
    "CLOUDFLARE_API_KEY",
}


def _render_platform(env: str) -> list[dict]:
    values_file = REPO_ROOT / f"argo/environments/{env}/platform-values.yaml"
    proc = subprocess.run(
        ["helm", "template", "platform", str(PLATFORM_CHART_DIR), "-f", str(values_file)],
        check=True,
        capture_output=True,
        text=True,
    )
    return [d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict)]


def _litellm_config(docs: list[dict]) -> dict:
    litellm_cm = next(
        d
        for d in docs
        if d.get("kind") == "ConfigMap"
        and d.get("metadata", {}).get("name") == "litellm-config"
    )
    return yaml.safe_load(litellm_cm["data"]["config.yaml"])


def _litellm_container_env(docs: list[dict]) -> dict[str, dict]:
    litellm_deploy = next(
        d
        for d in docs
        if d.get("kind") == "Deployment" and d.get("metadata", {}).get("name") == "litellm"
    )
    containers = litellm_deploy["spec"]["template"]["spec"]["containers"]
    container = next(c for c in containers if c["name"] == "litellm")
    return {e["name"]: e for e in container.get("env", [])}


def _litellm_externalsecret(docs: list[dict]) -> dict:
    return next(d for d in docs if d.get("kind") == "ExternalSecret")


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestStagingModelScoping(unittest.TestCase):
    def test_staging_serves_only_the_reduced_model_set(self) -> None:
        config = _litellm_config(_render_platform("staging"))
        groups = {entry["model_name"] for entry in config["model_list"]}
        self.assertEqual(groups, STAGING_MODEL_GROUPS)

    def test_staging_router_settings_reference_no_dropped_group(self) -> None:
        config = _litellm_config(_render_platform("staging"))
        groups = {entry["model_name"] for entry in config["model_list"]}
        router_settings = config.get("router_settings") or {}
        for fallback_map in router_settings.get("fallbacks") or []:
            for source, targets in fallback_map.items():
                self.assertIn(source, groups, "fallback source must be served")
                for target in targets:
                    self.assertIn(target, groups, "fallback target must be served")
        for alias, target in (router_settings.get("model_group_alias") or {}).items():
            self.assertIn(target, groups, f"alias {alias} points at an unserved group")

    def test_prod_still_serves_every_model_group(self) -> None:
        prod_groups = {
            entry["model_name"] for entry in _litellm_config(_render_platform("prod"))["model_list"]
        }
        self.assertTrue(
            STAGING_MODEL_GROUPS.issubset(prod_groups),
            "prod must keep serving the groups staging retains",
        )
        self.assertGreater(len(prod_groups), len(STAGING_MODEL_GROUPS))


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestProviderSecretScoping(unittest.TestCase):
    def test_staging_container_env_excludes_unused_provider_credentials(self) -> None:
        env = _litellm_container_env(_render_platform("staging"))
        self.assertEqual(STAGING_ABSENT_KEYS & set(env), set())
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(set(env)))

    def test_staging_externalsecret_does_not_fetch_unused_provider_credentials(self) -> None:
        external_secret = _litellm_externalsecret(_render_platform("staging"))
        materialised = {item["secretKey"] for item in external_secret["spec"]["data"]}
        template_keys = {
            key.upper() for key in external_secret["spec"]["target"]["template"]["data"]
        }
        self.assertEqual(STAGING_ABSENT_KEYS & materialised, set())
        self.assertEqual(STAGING_ABSENT_KEYS & template_keys, set())
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(materialised))
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(template_keys))

    def test_prod_keeps_the_full_credential_set(self) -> None:
        docs = _render_platform("prod")
        env = _litellm_container_env(docs)
        materialised = {
            item["secretKey"] for item in _litellm_externalsecret(docs)["spec"]["data"]
        }
        self.assertTrue(STAGING_ABSENT_KEYS.issubset(set(env)))
        self.assertTrue(STAGING_ABSENT_KEYS.issubset(materialised))

    def test_every_injected_secret_key_is_materialised_by_the_externalsecret(self) -> None:
        # An env var that references a Secret key nothing materialises silently disappears
        # from the pod (optional: true), which is worse than a visible missing credential.
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                docs = _render_platform(env)
                container_env = _litellm_container_env(docs)
                # With target.template set, the Secret's keys are exactly the template keys.
                external_secret = _litellm_externalsecret(docs)
                materialised = {
                    key.lower() for key in external_secret["spec"]["target"]["template"]["data"]
                }
                referenced = {
                    spec["valueFrom"]["secretKeyRef"]["key"].lower()
                    for spec in container_env.values()
                    if "valueFrom" in spec
                    and "secretKeyRef" in spec["valueFrom"]
                }
                self.assertTrue(
                    referenced.issubset(materialised),
                    f"env references unmaterialised secret keys: {referenced - materialised}",
                )


if __name__ == "__main__":
    unittest.main()
