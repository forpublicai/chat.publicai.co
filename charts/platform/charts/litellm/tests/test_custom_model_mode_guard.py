#!/usr/bin/env python3
"""Unit and Helm rendering tests for custom_model_mode_guard.py and Cohere model modes."""

from __future__ import annotations

import enum
import importlib.util
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import yaml

LITELLM_CHART_DIR = Path(__file__).resolve().parents[1]
PLATFORM_CHART_DIR = LITELLM_CHART_DIR.parents[1]
REPO_ROOT = PLATFORM_CHART_DIR.parents[1]
GUARD_PATH = LITELLM_CHART_DIR / "custom_model_mode_guard.py"


class FakeHTTPException(Exception):
    def __init__(self, status_code: int, detail: Any = None) -> None:
        super().__init__(f"{status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class FakeCustomLogger:
    enforces_request_content: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass


class FakeUserAPIKeyAuth:
    def __init__(self, *, team_id: Optional[str] = None) -> None:
        self.team_id = team_id


class FakeRouter:
    def __init__(
        self,
        *,
        model_list: Optional[List[Dict[str, Any]]] = None,
        model_group_alias: Optional[Dict[str, str]] = None,
        team_model_map: Optional[Dict[Tuple[str, str], str]] = None,
        with_get_configured_mode: bool = True,
    ) -> None:
        self.model_list = model_list or []
        self.model_group_alias = model_group_alias or {}
        self._team_model_map = team_model_map or {}
        self.model_name_to_deployment_indices: Dict[str, List[int]] = {}
        for idx, dep in enumerate(self.model_list):
            name = dep.get("model_name")
            if isinstance(name, str):
                self.model_name_to_deployment_indices.setdefault(name, []).append(idx)
        self._with_get_configured_mode = with_get_configured_mode
        if not with_get_configured_mode:
            self.get_configured_mode = None  # type: ignore[assignment]

    def map_team_model(self, model_name: str, team_id: str) -> Optional[str]:
        return self._team_model_map.get((model_name, team_id))

    def get_configured_mode(self, model_name: str) -> Optional[str]:
        indices = self.model_name_to_deployment_indices.get(model_name)
        if not indices:
            return None
        model_info = self.model_list[indices[0]].get("model_info") or {}
        mode = model_info.get("mode")
        if isinstance(mode, str) and mode.strip():
            return mode
        return None


def _load_guard_module(
    llm_router: Any = None,
) -> Tuple[types.ModuleType, type, Dict[str, types.ModuleType]]:
    """Load custom_model_mode_guard.py with scoped stubs for litellm/fastapi."""
    try:
        import fastapi

        http_exc_cls = fastapi.HTTPException
        extra_modules: Dict[str, types.ModuleType] = {}
    except ImportError:
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.HTTPException = FakeHTTPException
        http_exc_cls = FakeHTTPException
        extra_modules = {"fastapi": fake_fastapi}

    litellm_mod = types.ModuleType("litellm")
    logging_mod = types.ModuleType("litellm._logging")
    logging_mod.verbose_logger = mock.MagicMock()

    integrations_mod = types.ModuleType("litellm.integrations")
    custom_logger_mod = types.ModuleType("litellm.integrations.custom_logger")
    custom_logger_mod.CustomLogger = FakeCustomLogger

    proxy_mod = types.ModuleType("litellm.proxy")
    types_mod = types.ModuleType("litellm.proxy._types")
    types_mod.UserAPIKeyAuth = FakeUserAPIKeyAuth

    proxy_server_mod = types.ModuleType("litellm.proxy.proxy_server")
    proxy_server_mod.llm_router = llm_router
    proxy_mod.proxy_server = proxy_server_mod

    stub_modules: Dict[str, types.ModuleType] = {
        "litellm": litellm_mod,
        "litellm._logging": logging_mod,
        "litellm.integrations": integrations_mod,
        "litellm.integrations.custom_logger": custom_logger_mod,
        "litellm.proxy": proxy_mod,
        "litellm.proxy._types": types_mod,
        "litellm.proxy.proxy_server": proxy_server_mod,
        **extra_modules,
    }

    with mock.patch.dict(sys.modules, stub_modules):
        spec = importlib.util.spec_from_file_location(
            "litellm_custom_model_mode_guard_under_test", GUARD_PATH
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    return module, http_exc_cls, stub_modules


class FakeCallTypeEnum(enum.Enum):
    ACOMPLETION = "acompletion"
    AEMBEDDING = "aembedding"
    RERANK = "rerank"


class TestModelModeGuardCallback(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.router = FakeRouter(
            model_list=[
                {
                    "model_name": "Cohere/Cohere-embed-multilingual-v3.0",
                    "litellm_params": {"model": "bedrock/cohere.embed-multilingual-v3"},
                    "model_info": {
                        "mode": "embedding",
                        "access_groups": ["chat-private"],
                    },
                },
                {
                    "model_name": "Cohere/rerank-v3.5",
                    "litellm_params": {
                        "model": "bedrock/arn:aws:bedrock:eu-central-1::foundation-model/cohere.rerank-v3-5:0"
                    },
                    "model_info": {
                        "mode": "rerank",
                        "access_groups": ["chat-private"],
                    },
                },
                {
                    "model_name": "mistralai/mistral-large-2610",
                    "litellm_params": {"model": "mistral/mistral-large-4"},
                    "model_info": {"access_groups": ["alpha-public"]},
                },
                {
                    "model_name": "explicit-chat-model",
                    "litellm_params": {"model": "openai/chat-model"},
                    "model_info": {"mode": "chat", "access_groups": ["api"]},
                },
            ],
            model_group_alias={
                "embed-alias": "Cohere/Cohere-embed-multilingual-v3.0",
                "rerank-alias": "Cohere/rerank-v3.5",
                "chat-alias": "mistralai/mistral-large-2610",
                "cycle-a": "cycle-b",
                "cycle-b": "cycle-a",
            },
            team_model_map={
                ("team-embed", "team-1"): "Cohere/Cohere-embed-multilingual-v3.0",
            },
        )
        self.mod, self.http_exc_cls, self.stub_modules = _load_guard_module(
            llm_router=self.router
        )
        self.callback = self.mod.model_mode_guard_callback

    def test_callback_hooks_discovered_by_litellm_capabilities(self) -> None:
        """LiteLLM inspects cls.__dict__ directly for async_pre_call_hook."""
        self.assertIsInstance(self.callback, FakeCustomLogger)
        self.assertIn("async_pre_call_hook", type(self.callback).__dict__)

    async def test_embedding_model_allows_embedding_calls(self) -> None:
        for call_type in ("aembedding", "embedding", FakeCallTypeEnum.AEMBEDDING):
            with self.subTest(call_type=call_type):
                payload = {
                    "model": "Cohere/Cohere-embed-multilingual-v3.0",
                    "input": ["hello"],
                }
                with mock.patch.dict(sys.modules, self.stub_modules):
                    result = await self.callback.async_pre_call_hook(
                        FakeUserAPIKeyAuth(), None, payload, call_type
                    )
                self.assertIs(result, payload)

    async def test_embedding_model_rejects_chat_and_incompatible_calls(self) -> None:
        for call_type in (
            "acompletion",
            "completion",
            "atext_completion",
            "aresponses",
            "anthropic_messages",
            "rerank",
            "arerank",
            FakeCallTypeEnum.ACOMPLETION,
        ):
            with self.subTest(call_type=call_type):
                payload = {
                    "model": "Cohere/Cohere-embed-multilingual-v3.0",
                    "messages": [{"role": "user", "content": "hi"}],
                }
                with mock.patch.dict(sys.modules, self.stub_modules):
                    with self.assertRaises(self.http_exc_cls) as ctx:
                        await self.callback.async_pre_call_hook(
                            FakeUserAPIKeyAuth(), None, payload, call_type
                        )
                self.assertEqual(ctx.exception.status_code, 400)
                err = ctx.exception.detail["error"]
                self.assertEqual(err["code"], "unsupported_model_mode")
                self.assertEqual(err["type"], "invalid_request_error")
                self.assertEqual(err["param"], "model")
                self.assertIn("/v1/embeddings", err["message"])

    async def test_rerank_model_allows_rerank_calls(self) -> None:
        for call_type in ("rerank", "arerank", FakeCallTypeEnum.RERANK):
            with self.subTest(call_type=call_type):
                payload = {
                    "model": "Cohere/rerank-v3.5",
                    "query": "hello",
                    "documents": ["a", "b"],
                }
                with mock.patch.dict(sys.modules, self.stub_modules):
                    result = await self.callback.async_pre_call_hook(
                        FakeUserAPIKeyAuth(), None, payload, call_type
                    )
                self.assertIs(result, payload)

    async def test_rerank_model_rejects_chat_and_embedding_calls(self) -> None:
        for call_type in (
            "acompletion",
            "completion",
            "atext_completion",
            "aresponses",
            "anthropic_messages",
            "aembedding",
            "embedding",
        ):
            with self.subTest(call_type=call_type):
                payload = {
                    "model": "Cohere/rerank-v3.5",
                    "messages": [{"role": "user", "content": "hi"}],
                }
                with mock.patch.dict(sys.modules, self.stub_modules):
                    with self.assertRaises(self.http_exc_cls) as ctx:
                        await self.callback.async_pre_call_hook(
                            FakeUserAPIKeyAuth(), None, payload, call_type
                        )
                self.assertEqual(ctx.exception.status_code, 400)
                err = ctx.exception.detail["error"]
                self.assertEqual(err["code"], "unsupported_model_mode")
                self.assertIn("/v1/rerank", err["message"])

    async def test_chat_and_unconfigured_models_are_allowed(self) -> None:
        for model_name in (
            "mistralai/mistral-large-2610",
            "explicit-chat-model",
            "chat-alias",
            "unknown/model",
            "cycle-a",
        ):
            with self.subTest(model_name=model_name):
                payload = {"model": model_name, "messages": []}
                with mock.patch.dict(sys.modules, self.stub_modules):
                    result = await self.callback.async_pre_call_hook(
                        FakeUserAPIKeyAuth(), None, payload, "acompletion"
                    )
                self.assertIs(result, payload)

    async def test_rejects_alias_team_mapping_backend_name_and_batch_models(self) -> None:
        cases = [
            ("embed-alias", FakeUserAPIKeyAuth()),
            ("rerank-alias", FakeUserAPIKeyAuth()),
            ("team-embed", FakeUserAPIKeyAuth(team_id="team-1")),
            ("bedrock/cohere.embed-multilingual-v3", FakeUserAPIKeyAuth()),
            (
                "mistralai/mistral-large-2610, Cohere/Cohere-embed-multilingual-v3.0",
                FakeUserAPIKeyAuth(),
            ),
        ]
        for model_name, key_auth in cases:
            with self.subTest(model_name=model_name):
                payload = {"model": model_name, "messages": []}
                with mock.patch.dict(sys.modules, self.stub_modules):
                    with self.assertRaises(self.http_exc_cls) as ctx:
                        await self.callback.async_pre_call_hook(
                            key_auth, None, payload, "acompletion"
                        )
                self.assertEqual(ctx.exception.status_code, 400)

    async def test_fallback_model_list_lookup_without_get_configured_mode(self) -> None:
        legacy_router = FakeRouter(
            model_list=self.router.model_list,
            with_get_configured_mode=False,
        )
        mod, http_exc_cls, stubs = _load_guard_module(llm_router=legacy_router)
        payload = {"model": "Cohere/Cohere-embed-multilingual-v3.0", "messages": []}
        with mock.patch.dict(sys.modules, stubs):
            with self.assertRaises(http_exc_cls) as ctx:
                await mod.model_mode_guard_callback.async_pre_call_hook(
                    FakeUserAPIKeyAuth(), None, payload, "acompletion"
                )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_non_inference_and_missing_router_fail_open(self) -> None:
        payload = {"model": "Cohere/Cohere-embed-multilingual-v3.0"}
        with mock.patch.dict(sys.modules, self.stub_modules):
            res = await self.callback.async_pre_call_hook(
                FakeUserAPIKeyAuth(), None, payload, "call_mcp_tool"
            )
        self.assertIs(res, payload)

        mod_no_router, _, stubs_no_router = _load_guard_module(llm_router=None)
        with mock.patch.dict(sys.modules, stubs_no_router):
            res = await mod_no_router.model_mode_guard_callback.async_pre_call_hook(
                FakeUserAPIKeyAuth(), None, payload, "acompletion"
            )
        self.assertIs(res, payload)


class TestHelmRenderedCohereConfig(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "helm binary is required")
    def test_rendered_prod_and_staging_manifests_configure_cohere_modes_and_guard(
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
                guard_cm = next(
                    d
                    for d in docs
                    if d.get("kind") == "ConfigMap"
                    and d.get("metadata", {}).get("name")
                    == "litellm-custom-model-mode-guard"
                )
                litellm_deploy = next(
                    d
                    for d in docs
                    if d.get("kind") == "Deployment"
                    and d.get("metadata", {}).get("name") == "litellm"
                )

                self.assertIn("custom_model_mode_guard.py", guard_cm["data"])

                config = yaml.safe_load(litellm_cm["data"]["config.yaml"])
                callbacks = config["litellm_settings"]["callbacks"]
                self.assertIn(
                    "custom_model_mode_guard.model_mode_guard_callback", callbacks
                )

                models_by_name = {
                    m["model_name"]: m for m in config["model_list"]
                }
                cohere_groups = {
                    "Cohere/Cohere-embed-multilingual-v3.0",
                    "Cohere/rerank-v3.5",
                }
                if env == "prod":
                    embed = models_by_name["Cohere/Cohere-embed-multilingual-v3.0"]
                    rerank = models_by_name["Cohere/rerank-v3.5"]
                    self.assertEqual(embed["model_info"]["mode"], "embedding")
                    self.assertEqual(embed["model_info"]["access_groups"], ["chat-private"])
                    self.assertEqual(rerank["model_info"]["mode"], "rerank")
                    self.assertEqual(rerank["model_info"]["access_groups"], ["chat-private"])
                else:
                    # Staging runs a reduced model set and deliberately does not serve the
                    # Cohere embedding/rerank deployments, so the guard has nothing to scope.
                    self.assertEqual(cohere_groups & set(models_by_name), set())

                # Chat models remain mode-unset unless explicitly specified
                unscoped_models = [
                    m
                    for name, m in models_by_name.items()
                    if name not in cohere_groups
                    and "mode" not in (m.get("model_info") or {})
                ]
                self.assertGreater(
                    len(unscoped_models),
                    0,
                    "Expected at least one chat model without explicit model_info.mode",
                )

                # No LiteLLM fallbacks configured for Cohere embed/rerank groups
                fallbacks = config.get("router_settings", {}).get("fallbacks") or []
                fallback_sources = {k for entry in fallbacks for k in entry.keys()}
                self.assertNotIn("Cohere/Cohere-embed-multilingual-v3.0", fallback_sources)
                self.assertNotIn("Cohere/rerank-v3.5", fallback_sources)

                # Deployment checksum annotation and volume mount are wired
                annotations = litellm_deploy["spec"]["template"]["metadata"]["annotations"]
                self.assertIn("checksum/custom-model-mode-guard", annotations)
                container = litellm_deploy["spec"]["template"]["spec"]["containers"][0]
                mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
                self.assertIn("/app/custom_model_mode_guard.py", mount_paths)


if __name__ == "__main__":
    unittest.main()
