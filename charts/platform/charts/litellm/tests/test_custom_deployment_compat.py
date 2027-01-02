#!/usr/bin/env python3
"""Unit and Helm rendering tests for custom_deployment_compat.py."""

from __future__ import annotations

import copy
import enum
import importlib.util
import shutil
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import yaml

LITELLM_CHART_DIR = Path(__file__).resolve().parents[1]
PLATFORM_CHART_DIR = LITELLM_CHART_DIR.parents[1]
REPO_ROOT = PLATFORM_CHART_DIR.parents[1]
COMPAT_PATH = LITELLM_CHART_DIR / "custom_deployment_compat.py"


class FakeCustomLogger:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass


class FakeCallTypeEnum(enum.Enum):
    ACOMPLETION = "acompletion"
    COMPLETION = "completion"
    AEMBEDDING = "aembedding"
    RERANK = "rerank"
    ATRANSCRIPTION = "atranscription"


class FakeValueHolder:
    def __init__(self, val: float) -> None:
        self._val = float(val)

    def get(self) -> float:
        return self._val


class FakeGaugeChild:
    def __init__(self, val: float) -> None:
        self._value = FakeValueHolder(val)
        self.set_calls: List[float] = []

    def set(self, val: float) -> None:
        self.set_calls.append(float(val))
        self._value = FakeValueHolder(val)


class FakeGauge:
    def __init__(
        self,
        labelnames: Tuple[str, ...] = (
            "litellm_model_name",
            "model_id",
            "api_base",
            "api_provider",
        ),
    ) -> None:
        self._labelnames = labelnames
        self._metrics: Dict[Tuple[str, ...], FakeGaugeChild] = {}
        self._lock = threading.Lock()

    def seed(self, labels: Tuple[str, ...], value: float) -> FakeGaugeChild:
        child = FakeGaugeChild(value)
        self._metrics[labels] = child
        return child


class FakePrometheusLogger:
    def __init__(self, gauge: Optional[FakeGauge] = None) -> None:
        self.litellm_deployment_state = gauge if gauge is not None else FakeGauge()


def _load_compat_module(
    *,
    prometheus_logger: Optional[FakePrometheusLogger] = None,
    register_in_callbacks: bool = True,
    register_in_async_success: bool = False,
) -> Tuple[types.ModuleType, Dict[str, types.ModuleType]]:
    """Load custom_deployment_compat.py with scoped stubs for litellm."""
    litellm_mod = types.ModuleType("litellm")
    litellm_mod.callbacks = (
        [prometheus_logger] if (prometheus_logger is not None and register_in_callbacks) else []
    )
    litellm_mod._async_success_callback = (
        [prometheus_logger]
        if (prometheus_logger is not None and register_in_async_success)
        else []
    )
    litellm_mod.success_callback = []

    logging_mod = types.ModuleType("litellm._logging")
    logging_mod.verbose_logger = mock.MagicMock()

    integrations_mod = types.ModuleType("litellm.integrations")
    custom_logger_mod = types.ModuleType("litellm.integrations.custom_logger")
    custom_logger_mod.CustomLogger = FakeCustomLogger

    router_utils_mod = types.ModuleType("litellm.router_utils")
    cooldown_callbacks_mod = types.ModuleType("litellm.router_utils.cooldown_callbacks")
    cooldown_callbacks_mod.get_prometheus_logger_from_callbacks = (
        lambda: prometheus_logger
    )

    types_mod = types.ModuleType("litellm.types")
    types_integrations_mod = types.ModuleType("litellm.types.integrations")
    types_prom_mod = types.ModuleType("litellm.types.integrations.prometheus")
    types_prom_mod.sanitize_prometheus_label_value = lambda v: (
        "" if v is None else str(v)
    )

    stub_modules: Dict[str, types.ModuleType] = {
        "litellm": litellm_mod,
        "litellm._logging": logging_mod,
        "litellm.integrations": integrations_mod,
        "litellm.integrations.custom_logger": custom_logger_mod,
        "litellm.router_utils": router_utils_mod,
        "litellm.router_utils.cooldown_callbacks": cooldown_callbacks_mod,
        "litellm.types": types_mod,
        "litellm.types.integrations": types_integrations_mod,
        "litellm.types.integrations.prometheus": types_prom_mod,
    }

    with mock.patch.dict(sys.modules, stub_modules):
        spec = importlib.util.spec_from_file_location(
            "litellm_custom_deployment_compat_under_test", COMPAT_PATH
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    return module, stub_modules


class TestInfomaniakResponseFormatCompat(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mod, self.stub_modules = _load_compat_module()
        self.callback = self.mod.deployment_compat_callback

    def test_callback_hooks_discovered_by_litellm_capabilities(self) -> None:
        self.assertIsInstance(self.callback, FakeCustomLogger)
        self.assertIn("async_pre_call_deployment_hook", type(self.callback).__dict__)
        self.assertIn("async_log_success_event", type(self.callback).__dict__)
        self.assertIn("log_success_event", type(self.callback).__dict__)

    def test_is_infomaniak_api_base_host_matching(self) -> None:
        valid = [
            "https://api.infomaniak.com/2/ai/106744/openai/v1",
            "https://API.INFOMANIAK.COM/2/ai/106744/openai/v1",
            "https://api.infomaniak.com./v1",
            "http://infomaniak.com/v1",
            "https://eu.api.infomaniak.com/v1",
        ]
        invalid = [
            None,
            "",
            "https://maas.phoeniqs.com/v1",
            "https://api.featherless.ai/v1",
            "https://evil.example/?q=api.infomaniak.com",
            "https://fake-infomaniak.com/v1",
            "ftp://api.infomaniak.com/v1",
        ]
        for url in valid:
            with self.subTest(valid=url):
                self.assertTrue(self.mod.is_infomaniak_api_base(url))
        for url in invalid:
            with self.subTest(invalid=url):
                self.assertFalse(self.mod.is_infomaniak_api_base(url))

    async def test_rewrites_json_object_to_unconstrained_json_schema_for_infomaniak(
        self,
    ) -> None:
        for call_type in ("acompletion", "completion", FakeCallTypeEnum.ACOMPLETION):
            with self.subTest(call_type=call_type):
                original_rf = {"type": "json_object"}
                kwargs = {
                    "model": "openai/swiss-ai/Apertus-70B-Instruct-2509",
                    "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
                    "messages": [{"role": "user", "content": "Return JSON"}],
                    "response_format": original_rf,
                }
                snapshot = copy.deepcopy(kwargs)
                result = await self.callback.async_pre_call_deployment_hook(
                    kwargs, call_type
                )
                self.assertIsNotNone(result)
                assert result is not None
                self.assertEqual(
                    result["response_format"],
                    {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "json_object",
                            "strict": False,
                            "schema": {
                                "type": "object",
                                "additionalProperties": True,
                            },
                        },
                    },
                )
                # Caller dicts must never be mutated in place (safe for sibling retries)
                self.assertEqual(kwargs, snapshot)
                self.assertEqual(original_rf, {"type": "json_object"})

    async def test_preserves_custom_response_schema_on_json_object(self) -> None:
        custom_schema = {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        }
        kwargs = {
            "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
            "response_format": {
                "type": "json_object",
                "response_schema": custom_schema,
            },
        }
        result = await self.callback.async_pre_call_deployment_hook(
            kwargs, FakeCallTypeEnum.ACOMPLETION
        )
        assert result is not None
        self.assertEqual(
            result["response_format"]["json_schema"]["schema"], custom_schema
        )
        self.assertIsNot(
            result["response_format"]["json_schema"]["schema"], custom_schema
        )

    async def test_omits_text_response_format_for_infomaniak(self) -> None:
        kwargs = {
            "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
            "messages": [{"role": "user", "content": "Hello"}],
            "response_format": {"type": "text"},
        }
        snapshot = copy.deepcopy(kwargs)
        result = await self.callback.async_pre_call_deployment_hook(
            kwargs, "acompletion"
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertNotIn("response_format", result)
        self.assertEqual(kwargs, snapshot)

    async def test_rewrites_and_omits_extra_body_response_format(self) -> None:
        kwargs_json = {
            "base_url": "https://api.infomaniak.com/2/ai/106744/openai/v1",
            "extra_body": {
                "response_format": {"type": "json_object"},
                "other_param": 123,
            },
        }
        res_json = await self.callback.async_pre_call_deployment_hook(
            kwargs_json, "acompletion"
        )
        assert res_json is not None
        self.assertEqual(
            res_json["extra_body"]["response_format"]["type"], "json_schema"
        )
        self.assertEqual(res_json["extra_body"]["other_param"], 123)
        self.assertEqual(
            kwargs_json["extra_body"]["response_format"], {"type": "json_object"}
        )

        kwargs_text = {
            "litellm_params": {
                "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1"
            },
            "extra_body": {"response_format": {"type": "text"}},
        }
        res_text = await self.callback.async_pre_call_deployment_hook(
            kwargs_text, "acompletion"
        )
        assert res_text is not None
        self.assertNotIn("extra_body", res_text)
        self.assertEqual(
            kwargs_text["extra_body"], {"response_format": {"type": "text"}}
        )

    async def test_extracts_api_base_from_logging_obj_fallback(self) -> None:
        logging_obj = types.SimpleNamespace(
            litellm_params={
                "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1"
            }
        )
        kwargs = {
            "litellm_logging_obj": logging_obj,
            "response_format": {"type": "json_object"},
        }
        result = await self.callback.async_pre_call_deployment_hook(
            kwargs, "acompletion"
        )
        assert result is not None
        self.assertEqual(result["response_format"]["type"], "json_schema")

    async def test_leaves_json_schema_and_non_infomaniak_and_non_chat_untouched(
        self,
    ) -> None:
        cases = [
            # Explicit json_schema on Infomaniak passes through untouched
            (
                {
                    "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "custom",
                            "strict": True,
                            "schema": {"type": "object"},
                        },
                    },
                },
                "acompletion",
            ),
            # Phoeniqs supports json_object natively
            (
                {
                    "api_base": "https://maas.phoeniqs.com/v1",
                    "response_format": {"type": "json_object"},
                },
                "acompletion",
            ),
            # Phoeniqs supports text natively
            (
                {
                    "api_base": "https://maas.phoeniqs.com/v1",
                    "response_format": {"type": "text"},
                },
                "acompletion",
            ),
            # Non-chat call types untouched
            (
                {
                    "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
                    "response_format": {"type": "json_object"},
                },
                FakeCallTypeEnum.AEMBEDDING,
            ),
            (
                {
                    "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
                    "response_format": "verbose_json",
                },
                FakeCallTypeEnum.ATRANSCRIPTION,
            ),
            # Missing response_format untouched
            (
                {
                    "api_base": "https://api.infomaniak.com/2/ai/106744/openai/v1",
                },
                "acompletion",
            ),
        ]
        for kwargs, call_type in cases:
            with self.subTest(kwargs=kwargs, call_type=call_type):
                result = await self.callback.async_pre_call_deployment_hook(
                    kwargs, call_type
                )
                self.assertIsNone(result)


class TestDeploymentStateReconciliation(unittest.IsolatedAsyncioTestCase):
    async def test_clears_orphaned_cooldown_series_with_mismatched_model_name_and_api_base(
        self,
    ) -> None:
        gauge = FakeGauge()
        phoeniqs_id = "e11b980a73f1182bbd7dfb99bad02849092292b90343bc533c54f7e8295fb0aa"
        other_id = "9999999999999999999999999999999999999999999999999999999999999999"

        # Orphaned cooldown series written by router_cooldown_event_callback using model_name
        stale_cooldown = gauge.seed(
            ("swiss-ai/apertus-v1.5-70b", phoeniqs_id, "https://maas.phoeniqs.com/v1", "openai"),
            2.0,
        )
        # Canonical healthy series written by PrometheusLogger.set_deployment_healthy
        canonical_healthy = gauge.seed(
            ("inference-apertus-v15-70b", phoeniqs_id, "https://maas.phoeniqs.com/v1", "openai"),
            0.0,
        )
        # Also simulate an api_base mismatch series for the same model_id
        stale_api_base = gauge.seed(
            ("inference-apertus-v15-70b", phoeniqs_id, "", "openai"),
            1.0,
        )
        # Unrelated deployment legitimately in outage must stay at 2.0
        other_outage = gauge.seed(
            ("other/model", other_id, "https://other.example/v1", "openai"),
            2.0,
        )

        prom = FakePrometheusLogger(gauge)
        mod, stub_modules = _load_compat_module(prometheus_logger=prom)

        success_kwargs = {
            "standard_logging_object": {
                "model_id": phoeniqs_id,
                "model_group": "swiss-ai/apertus-v1.5-70b",
            }
        }
        with mock.patch.dict(sys.modules, stub_modules):
            await mod.deployment_compat_callback.async_log_success_event(
                success_kwargs, None, None, None
            )

        self.assertEqual(stale_cooldown._value.get(), 0.0)
        self.assertEqual(stale_cooldown.set_calls, [0.0])
        self.assertEqual(stale_api_base._value.get(), 0.0)
        self.assertEqual(stale_api_base.set_calls, [0.0])
        # Already healthy series is not redundantly written
        self.assertEqual(canonical_healthy.set_calls, [])
        # Other deployment's real outage state is preserved
        self.assertEqual(other_outage._value.get(), 2.0)
        self.assertEqual(other_outage.set_calls, [])

    def test_sync_log_success_event_and_metadata_model_id_fallback(self) -> None:
        gauge = FakeGauge()
        dep_id = "d40da7701b2db50d2328f3f3f09f01dd45c467a6b979e7bc03b4293f95f0d315"
        stale = gauge.seed(
            (
                "swiss-ai/apertus-70b-instruct",
                dep_id,
                "https://api.infomaniak.com/2/ai/106744/openai/v1",
                "openai",
            ),
            2.0,
        )
        prom = FakePrometheusLogger(gauge)
        mod, stub_modules = _load_compat_module(
            prometheus_logger=prom,
            register_in_callbacks=False,
            register_in_async_success=True,
        )

        kwargs = {
            "litellm_params": {
                "metadata": {"model_info": {"id": dep_id}},
            }
        }
        with mock.patch.dict(sys.modules, stub_modules):
            mod.deployment_compat_callback.log_success_event(kwargs, None, None, None)

        self.assertEqual(stale._value.get(), 0.0)

    async def test_handles_missing_model_id_missing_prometheus_and_excluded_label(
        self,
    ) -> None:
        # Missing PrometheusLogger
        mod_none, stubs_none = _load_compat_module(prometheus_logger=None)
        with mock.patch.dict(sys.modules, stubs_none):
            self.assertEqual(
                mod_none.reconcile_deployment_state_healthy(
                    {"standard_logging_object": {"model_id": "abc"}}
                ),
                0,
            )

        # Missing or empty model_id
        gauge = FakeGauge()
        stale = gauge.seed(("m", "", "https://x", "openai"), 2.0)
        prom = FakePrometheusLogger(gauge)
        mod, stubs = _load_compat_module(prometheus_logger=prom)
        with mock.patch.dict(sys.modules, stubs):
            self.assertEqual(
                mod.reconcile_deployment_state_healthy(
                    {"standard_logging_object": {"model_id": ""}}
                ),
                0,
            )
            self.assertEqual(mod.reconcile_deployment_state_healthy({}), 0)
        self.assertEqual(stale._value.get(), 2.0)

        # Gauge without model_id label (e.g., excluded via prometheus_exclude_labels)
        gauge_no_id = FakeGauge(labelnames=("litellm_model_name", "api_base"))
        gauge_no_id.seed(("m", "https://x"), 2.0)
        mod_no_id, stubs_no_id = _load_compat_module(
            prometheus_logger=FakePrometheusLogger(gauge_no_id)
        )
        with mock.patch.dict(sys.modules, stubs_no_id):
            self.assertEqual(
                mod_no_id.reconcile_deployment_state_healthy(
                    {"standard_logging_object": {"model_id": "abc"}}
                ),
                0,
            )


class TestHelmRenderedDeploymentCompatConfig(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_rendered_prod_and_staging_manifests_wire_deployment_compat_callback(
        self,
    ) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values_file = REPO_ROOT / f"argo/environments/{env}/platform-values.yaml"
                proc = subprocess.run(
                    [
                        "helm",
                        "template",
                        "platform",
                        str(PLATFORM_CHART_DIR),
                        "-f",
                        str(values_file),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                docs = [d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict)]

                litellm_cm = next(
                    d
                    for d in docs
                    if d.get("kind") == "ConfigMap"
                    and d.get("metadata", {}).get("name") == "litellm-config"
                )
                compat_cm = next(
                    d
                    for d in docs
                    if d.get("kind") == "ConfigMap"
                    and d.get("metadata", {}).get("name")
                    == "litellm-custom-deployment-compat"
                )
                litellm_deploy = next(
                    d
                    for d in docs
                    if d.get("kind") == "Deployment"
                    and d.get("metadata", {}).get("name") == "litellm"
                )

                self.assertIn("custom_deployment_compat.py", compat_cm["data"])

                config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
                callbacks = config["litellm_settings"]["callbacks"]
                self.assertIn(
                    "custom_deployment_compat.deployment_compat_callback", callbacks
                )

                # Confirm no router/model fallbacks were added for Apertus model groups
                fallbacks = config.get("router_settings", {}).get("fallbacks") or []
                fallback_sources = {k for entry in fallbacks for k in entry.keys()}
                self.assertNotIn("swiss-ai/apertus-70b-instruct", fallback_sources)
                self.assertNotIn("swiss-ai/apertus-v1.5-70b", fallback_sources)

                # Deployment checksum annotation, volumeMount, and volume are wired
                annotations = litellm_deploy["spec"]["template"]["metadata"]["annotations"]
                self.assertIn("checksum/custom-deployment-compat", annotations)
                container = litellm_deploy["spec"]["template"]["spec"]["containers"][0]
                mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
                self.assertIn("/app/custom_deployment_compat.py", mount_paths)
                volume_names = {
                    v["name"]
                    for v in litellm_deploy["spec"]["template"]["spec"]["volumes"]
                }
                self.assertIn("custom-deployment-compat-volume", volume_names)


if __name__ == "__main__":
    unittest.main()
