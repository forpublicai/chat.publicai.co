"""Helm template tests for per-environment model and credential scoping.

Provider credentials are auto-derived at Helm render time from ``os.environ/<KEY>``
references in the active ``models/**/*.yaml`` and ``passthrough/**/*.yaml`` files
for ``.Values.global.environment`` (plus any ``secrets.extraProviderApiKeys``).
Neither ``litellm-secrets`` (ExternalSecret) nor the ``litellm`` container env
may carry credentials for models or pass-through endpoints that the environment
does not route.
"""

from pathlib import Path
import re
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

# Staging-only model groups intentionally excluded from prod.
STAGING_ONLY_MODEL_GROUPS: set[str] = set()

# Infrastructure / alerting secrets wired independently of active model files.
INFRA_SECRET_KEYS = {
    "DB_PASSWORD",
    "DB_HOST",
    "DATABASE_URL",
    "REDIS_URL",
    "REDIS_HOST",
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "LAGO_API_KEY",
    "HF_CURRENT_AI_CREDITS",
    "SLACK_WEBHOOK_URL",
    "PAI_STAGING_ROUTER_API_KEY",
}

# Provider credentials staging must not carry (prod-only, disabled, or unused everywhere).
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
    "CLOUDFLARE_ACCOUNT_ID",
    "JUELICH_API_KEY",
}

# Credentials the surviving active staging deployments (and enabled pass-through endpoints) need.
STAGING_REQUIRED_KEYS = {
    "INFOMANIAK_API_KEY",
    "PHOENIQS_API_KEY",
    "NEXBIT_API_KEY",
    "IMPOSSIBL_API_KEY",
    "CLOUDFLARE_API_KEY",
}


def _render_platform(env: str, extra_args: list[str] | None = None) -> list[dict]:
    values_file = REPO_ROOT / f"argo/environments/{env}/platform-values.yaml"
    cmd = ["helm", "template", "platform", str(PLATFORM_CHART_DIR), "-f", str(values_file)]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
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
    return next(
        d
        for d in docs
        if d.get("kind") == "ExternalSecret"
        and d.get("metadata", {}).get("name") == "litellm-secrets"
    )


def _referenced_provider_keys_in_config(config: dict) -> set[str]:
    """Extract all os.environ/<KEY> provider refs from rendered model_list & pass_through_endpoints."""
    sections = {
        "model_list": config.get("model_list") or [],
        "pass_through_endpoints": (config.get("general_settings") or {}).get(
            "pass_through_endpoints"
        )
        or [],
    }
    found = set(re.findall(r"os\.environ/([A-Za-z0-9_]+)", yaml.safe_dump(sections)))
    return found - INFRA_SECRET_KEYS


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
        shared_groups = STAGING_MODEL_GROUPS - STAGING_ONLY_MODEL_GROUPS
        self.assertTrue(
            shared_groups.issubset(prod_groups),
            "prod must keep serving the shared groups staging retains",
        )
        self.assertEqual(
            STAGING_ONLY_MODEL_GROUPS & prod_groups,
            set(),
            "staging-only model groups must not be served in prod",
        )
        self.assertGreater(len(prod_groups), len(STAGING_MODEL_GROUPS))

    def test_phoeniqs_and_nextbit_enabled_in_prod_and_staging(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                config = _litellm_config(_render_platform(env))
                endpoints = {
                    (entry["model_name"], entry["litellm_params"].get("api_base"))
                    for entry in config["model_list"]
                }
                self.assertIn(
                    ("swiss-ai/apertus-v1.5-70b", "https://maas.phoeniqs.com/v1"),
                    endpoints,
                )
                self.assertIn(
                    ("swiss-ai/apertus-v1.5-70b", "https://api.infomaniak.com/2/ai/106744/openai/v1"),
                    endpoints,
                )
                self.assertIn(
                    ("BSC-LT/ALIA-40b-instruct", "https://api.nextbit256.com/v1"),
                    endpoints,
                )

    def test_mistral_medium_fallback_omits_disabled_scaleway_endpoint_in_prod(self) -> None:
        docs = _render_platform("prod")
        config = _litellm_config(docs)
        fallback_bases = [
            entry["litellm_params"].get("api_base")
            for entry in config["model_list"]
            if entry["model_name"] == "mistralai/mistral-medium-3-5-fallback"
        ]
        self.assertEqual(fallback_bases, ["https://openrouter.ai/api/v1"])

        env = _litellm_container_env(docs)
        es = _litellm_externalsecret(docs)
        es_data_keys = {item["secretKey"] for item in es["spec"]["data"]}
        self.assertNotIn("SCALEWAY_API_KEY", env)
        self.assertNotIn("SCALEWAY_API_KEY", es_data_keys)
        self.assertNotIn("scaleway_api_key", es["spec"]["target"]["template"]["data"])

        bielik_bases = [
            entry["litellm_params"].get("api_base")
            for entry in config["model_list"]
            if entry["model_name"] == "speakleash/Bielik-11B-v3.2-Instruct"
        ]
        self.assertEqual(bielik_bases, ["https://llmlab.plgrid.pl/api/v1"])


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestProviderSecretScoping(unittest.TestCase):
    def test_provider_secrets_match_active_config_in_every_environment(self) -> None:
        """Universal invariant: neither ExternalSecret nor pod env carries unused provider keys."""
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                docs = _render_platform(env)
                config = _litellm_config(docs)
                expected_provider_keys = _referenced_provider_keys_in_config(config)

                external_secret = _litellm_externalsecret(docs)
                es_data_provider_keys = {
                    item["secretKey"] for item in external_secret["spec"]["data"]
                } - INFRA_SECRET_KEYS
                es_template_provider_keys = {
                    key.upper() for key in external_secret["spec"]["target"]["template"]["data"]
                } - INFRA_SECRET_KEYS

                container_env = _litellm_container_env(docs)
                env_secret_provider_keys = {
                    name
                    for name, spec in container_env.items()
                    if "valueFrom" in spec
                    and "secretKeyRef" in spec["valueFrom"]
                    and spec["valueFrom"]["secretKeyRef"].get("name") == "litellm-secrets"
                } - INFRA_SECRET_KEYS

                self.assertEqual(es_data_provider_keys, expected_provider_keys)
                self.assertEqual(es_template_provider_keys, expected_provider_keys)
                self.assertEqual(env_secret_provider_keys, expected_provider_keys)

    def test_staging_excludes_unused_provider_credentials(self) -> None:
        docs = _render_platform("staging")
        env = _litellm_container_env(docs)
        external_secret = _litellm_externalsecret(docs)
        materialised = {item["secretKey"] for item in external_secret["spec"]["data"]}
        template_keys = {
            key.upper() for key in external_secret["spec"]["target"]["template"]["data"]
        }

        self.assertEqual(STAGING_ABSENT_KEYS & set(env), set())
        self.assertEqual(STAGING_ABSENT_KEYS & materialised, set())
        self.assertEqual(STAGING_ABSENT_KEYS & template_keys, set())
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(set(env)))
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(materialised))
        self.assertTrue(STAGING_REQUIRED_KEYS.issubset(template_keys))

    def test_swisscom_default_empty_option_applies_only_where_active(self) -> None:
        prod_es = _litellm_externalsecret(_render_platform("prod"))
        prod_tpl = prod_es["spec"]["target"]["template"]["data"]
        self.assertIn("swisscom_api_key", prod_tpl)
        self.assertIn('default ""', prod_tpl["swisscom_api_key"])

        staging_es = _litellm_externalsecret(_render_platform("staging"))
        self.assertNotIn("swisscom_api_key", staging_es["spec"]["target"]["template"]["data"])

    def test_extra_provider_api_keys_escape_hatch(self) -> None:
        docs = _render_platform(
            "staging",
            extra_args=["--set", "litellm.secrets.extraProviderApiKeys[0]=CUSTOM_IMPLICIT_API_KEY"],
        )
        env = _litellm_container_env(docs)
        es = _litellm_externalsecret(docs)
        es_data_keys = {item["secretKey"] for item in es["spec"]["data"]}
        self.assertIn("CUSTOM_IMPLICIT_API_KEY", env)
        self.assertIn("CUSTOM_IMPLICIT_API_KEY", es_data_keys)
        self.assertIn("custom_implicit_api_key", es["spec"]["target"]["template"]["data"])

    def test_every_injected_secret_key_is_materialised_by_the_externalsecret(self) -> None:
        # An env var that references a Secret key nothing materialises silently disappears
        # from the pod (optional: true), which is worse than a visible missing credential.
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                docs = _render_platform(env)
                container_env = _litellm_container_env(docs)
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
