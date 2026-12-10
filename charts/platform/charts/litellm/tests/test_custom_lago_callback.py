#!/usr/bin/env python3
"""Unit tests for charts/platform/charts/litellm/custom_lago_callback.py."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from _stubs import (
    FakeEmbeddingResponse,
    FakeModelResponse,
    load_custom_lago_callback,
)

BASE_ENV = {
    "LAGO_API_KEY": "lago-secret-key",
    "LAGO_API_BASE": "https://lago.example.org",
    "LAGO_API_EVENT_CODE": "public_ai_models",
}


class TestEnvironmentAndConfigLoading(unittest.TestCase):
    def test_validate_environment_raises_listing_missing_vars(self) -> None:
        mod, _ = load_custom_lago_callback(env=BASE_ENV)
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(Exception) as ctx:
                mod.LagoCustomCallback.validate_environment(mod.lago_callback)

        msg = str(ctx.exception)
        self.assertIn("LAGO_API_KEY", msg)
        self.assertIn("LAGO_API_BASE", msg)
        self.assertIn("LAGO_API_EVENT_CODE", msg)

    def test_loads_model_mappings_and_router_aliases_from_config(self) -> None:
        config_yaml = """
model_list:
  - model_name: swiss-ai/apertus-v1.5-70b
    litellm_params:
      model: openai/swiss-ai/Apertus-70B-Instruct
  - model_name: speakleash/Bielik-11B-v3.2-Instruct
    litellm_params:
      model: openai/speakleash/Bielik-11B-v3.2-Instruct
router_settings:
  model_group_alias:
    poland-alias: speakleash/Bielik-11B-v3.2-Instruct
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.yaml"
            cfg_path.write_text(config_yaml, encoding="utf-8")

            mod, _ = load_custom_lago_callback(
                env={**BASE_ENV, "LITELLM_CONFIG_PATH": str(cfg_path)}
            )
            mapping = mod.lago_callback.dynamic_model_mapping

        self.assertEqual(
            mapping["openai/swiss-ai/Apertus-70B-Instruct"],
            "swiss-ai/apertus-v1.5-70b",
        )
        self.assertEqual(
            mapping["swiss-ai/apertus-v1.5-70b"],
            "swiss-ai/apertus-v1.5-70b",
        )
        self.assertEqual(
            mapping["poland-alias"],
            "speakleash/Bielik-11B-v3.2-Instruct",
        )

    def test_invalid_yaml_config_falls_back_to_empty_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_cfg = Path(tmpdir) / "bad.yaml"
            bad_cfg.write_text("model_list: [unclosed", encoding="utf-8")

            mod, _ = load_custom_lago_callback(
                env={**BASE_ENV, "LITELLM_CONFIG_PATH": str(bad_cfg)}
            )

        self.assertEqual(mod.lago_callback.dynamic_model_mapping, {})


class TestExtractionAndNormalization(unittest.TestCase):
    def setUp(self) -> None:
        self.mod, _ = load_custom_lago_callback(env=BASE_ENV)
        self.cb = self.mod.lago_callback
        self.cb.dynamic_model_mapping = {
            "openai/swiss-ai/Apertus-70B-Instruct": "swiss-ai/apertus-v1.5-70b",
            "swiss-ai/apertus-v1.5-70b": "swiss-ai/apertus-v1.5-70b",
            "poland-alias": "speakleash/Bielik-11B-v3.2-Instruct",
        }

    def test_subscription_id_prefers_header_then_metadata_then_none(self) -> None:
        kwargs_both = {
            "litellm_params": {
                "proxy_server_request": {
                    "headers": {"x-zuplo-subscription-id": "sub-header"}
                },
                "metadata": {"subscription_id": "sub-meta"},
            }
        }
        self.assertEqual(self.cb._get_subscription_id(kwargs_both), "sub-header")

        kwargs_meta = {
            "litellm_params": {
                "proxy_server_request": None,
                "metadata": {"subscription_id": "sub-meta"},
            }
        }
        self.assertEqual(self.cb._get_subscription_id(kwargs_meta), "sub-meta")

        self.assertIsNone(self.cb._get_subscription_id({}))

    def test_canonical_model_name_priority_order(self) -> None:
        # 1. model_info.billing_model wins over everything
        self.assertEqual(
            self.cb._extract_canonical_model_name(
                {
                    "model": "openai/physical-model",
                    "model_group": "router-group",
                    "litellm_params": {
                        "model_info": {"billing_model": "explicit/billing-model"},
                        "proxy_server_request": {"body": {"model": "client-model"}},
                    },
                }
            ),
            "explicit/billing-model",
        )

        # 1b. Top-level kwargs.model_info.billing_model also works
        self.assertEqual(
            self.cb._extract_canonical_model_name(
                {"model_info": {"billing_model": "top-level/billing-model"}}
            ),
            "top-level/billing-model",
        )

        # 2. model_group (kwargs -> standard_logging_object -> metadata)
        self.assertEqual(
            self.cb._extract_canonical_model_name(
                {
                    "model": "openai/physical-model",
                    "standard_logging_object": {"model_group": "slo-group"},
                    "litellm_params": {
                        "proxy_server_request": {"body": {"model": "client-model"}},
                    },
                }
            ),
            "slo-group",
        )
        self.assertEqual(
            self.cb._extract_canonical_model_name(
                {
                    "litellm_params": {
                        "metadata": {"model_group": "meta-group"},
                        "proxy_server_request": {"body": {"model": "client-model"}},
                    }
                }
            ),
            "meta-group",
        )

        # 3. proxy_server_request.body.model
        self.assertEqual(
            self.cb._extract_canonical_model_name(
                {
                    "model": "openai/physical-model",
                    "litellm_params": {
                        "proxy_server_request": {"body": {"model": "client-model"}},
                    },
                }
            ),
            "client-model",
        )

        # 4. kwargs["model"] -> "unknown"
        self.assertEqual(
            self.cb._extract_canonical_model_name({"model": "openai/physical-model"}),
            "openai/physical-model",
        )
        self.assertEqual(self.cb._extract_canonical_model_name({}), "unknown")

    def test_normalize_model_name_rules(self) -> None:
        # Dynamic mapping hit
        self.assertEqual(
            self.cb._normalize_model_name("openai/swiss-ai/Apertus-70B-Instruct"),
            "swiss-ai/apertus-v1.5-70b",
        )
        # Router alias hit
        self.assertEqual(
            self.cb._normalize_model_name("poland-alias"),
            "speakleash/Bielik-11B-v3.2-Instruct",
        )
        # Static alias
        self.assertEqual(
            self.cb._normalize_model_name("auto_router/complexity_router"),
            "smart-router",
        )
        # Algorithmic strip of openai/ prefix and :provider tag + re-lookup
        self.assertEqual(
            self.cb._normalize_model_name("openai/swiss-ai/apertus-v1.5-70b:featherless-ai"),
            "swiss-ai/apertus-v1.5-70b",
        )
        # Unknown model cleaned algorithmically
        self.assertEqual(
            self.cb._normalize_model_name("openai/vendor/some-model:40b"),
            "vendor/some-model",
        )
        # Bedrock ARN is preserved (not split on ':')
        arn = "arn:aws:bedrock:eu-central-2:123456789012:inference-profile/model"
        self.assertEqual(self.cb._normalize_model_name(arn), arn)

    def test_create_event_payload_shape_and_unique_transaction_ids(self) -> None:
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            ev1 = self.cb._create_event(
                "sub-123", "openai/swiss-ai/Apertus-70B-Instruct", 42, "input"
            )
            ev2 = self.cb._create_event(
                "sub-123", "openai/swiss-ai/Apertus-70B-Instruct", 18, "output"
            )

        e1 = ev1["event"]
        e2 = ev2["event"]
        # Valid, distinct UUIDs
        uuid.UUID(e1["transaction_id"])
        uuid.UUID(e2["transaction_id"])
        self.assertNotEqual(e1["transaction_id"], e2["transaction_id"])

        self.assertEqual(e1["external_subscription_id"], "sub-123")
        self.assertEqual(e1["code"], "public_ai_models")
        self.assertIsInstance(e1["timestamp"], int)
        self.assertEqual(
            e1["properties"],
            {
                "tokens": 42,
                "model": "swiss-ai/apertus-v1.5-70b",
                "type": "input",
            },
        )
        self.assertEqual(e2["properties"]["type"], "output")


class TestSyncAndAsyncLogging(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mod, _ = load_custom_lago_callback(env=BASE_ENV)
        self.cb = self.mod.lago_callback
        self.cb.dynamic_model_mapping = {
            "openai/speakleash/Bielik-11B-v3.2-Instruct": "speakleash/Bielik-11B-v3.2-Instruct"
        }

    def _sample_kwargs(self, sub_id: str | None = "sub-42") -> dict:
        headers = {"x-zuplo-subscription-id": sub_id} if sub_id else {}
        return {
            "model": "openai/speakleash/Bielik-11B-v3.2-Instruct",
            "litellm_params": {"proxy_server_request": {"headers": headers}},
        }

    def test_sync_splits_input_and_output_events_and_joins_url(self) -> None:
        for base_url in ("https://lago.example.org", "https://lago.example.org/"):
            with self.subTest(base_url=base_url):
                self.cb.sync_http_handler.post.reset_mock()
                resp_ok = mock.MagicMock()
                self.cb.sync_http_handler.post.return_value = resp_ok

                model_resp = FakeModelResponse(
                    usage={"prompt_tokens": 120, "completion_tokens": 45}
                )
                with mock.patch.dict(
                    os.environ, {**BASE_ENV, "LAGO_API_BASE": base_url}, clear=False
                ):
                    self.cb.log_success_event(self._sample_kwargs(), model_resp, 0, 1)

                self.assertEqual(self.cb.sync_http_handler.post.call_count, 2)
                calls = self.cb.sync_http_handler.post.call_args_list

                input_call = calls[0].kwargs
                output_call = calls[1].kwargs
                self.assertEqual(input_call["url"], "https://lago.example.org/api/v1/events")
                self.assertEqual(output_call["url"], "https://lago.example.org/api/v1/events")
                self.assertEqual(
                    input_call["headers"]["Authorization"], "Bearer lago-secret-key"
                )

                input_body = json.loads(input_call["data"])
                output_body = json.loads(output_call["data"])
                self.assertEqual(input_body["event"]["properties"]["type"], "input")
                self.assertEqual(input_body["event"]["properties"]["tokens"], 120)
                self.assertEqual(
                    input_body["event"]["properties"]["model"],
                    "speakleash/Bielik-11B-v3.2-Instruct",
                )
                self.assertEqual(output_body["event"]["properties"]["type"], "output")
                self.assertEqual(output_body["event"]["properties"]["tokens"], 45)
                self.assertEqual(resp_ok.raise_for_status.call_count, 2)

    def test_sync_embedding_response_sends_only_input_event(self) -> None:
        emb_resp = FakeEmbeddingResponse(
            usage={"prompt_tokens": 75, "completion_tokens": 0}
        )
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            self.cb.log_success_event(self._sample_kwargs(), emb_resp, 0, 1)

        self.assertEqual(self.cb.sync_http_handler.post.call_count, 1)
        payload = json.loads(self.cb.sync_http_handler.post.call_args.kwargs["data"])
        self.assertEqual(payload["event"]["properties"]["type"], "input")
        self.assertEqual(payload["event"]["properties"]["tokens"], 75)

    def test_sync_skips_when_no_subscription_or_zero_tokens(self) -> None:
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            self.cb.log_success_event(
                self._sample_kwargs(sub_id=None),
                FakeModelResponse(usage={"prompt_tokens": 10, "completion_tokens": 5}),
                0,
                1,
            )
            self.cb.log_success_event(
                self._sample_kwargs(sub_id="sub-42"),
                FakeModelResponse(usage={"prompt_tokens": 0, "completion_tokens": 0}),
                0,
                1,
            )

        self.cb.sync_http_handler.post.assert_not_called()

    def test_sync_swallows_http_errors(self) -> None:
        bad_resp = mock.MagicMock()
        bad_resp.raise_for_status.side_effect = RuntimeError("500 from Lago")
        self.cb.sync_http_handler.post.return_value = bad_resp

        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            # Must not raise
            self.cb.log_success_event(
                self._sample_kwargs(),
                FakeModelResponse(usage={"prompt_tokens": 10, "completion_tokens": 5}),
                0,
                1,
            )

    async def test_async_splits_input_and_output_events(self) -> None:
        resp_ok = mock.MagicMock()
        self.cb.async_http_handler.post = mock.AsyncMock(return_value=resp_ok)

        model_resp = FakeModelResponse(
            usage={"prompt_tokens": 200, "completion_tokens": 80}
        )
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            await self.cb.async_log_success_event(
                self._sample_kwargs(), model_resp, 0, 1
            )

        self.assertEqual(self.cb.async_http_handler.post.await_count, 2)
        calls = self.cb.async_http_handler.post.await_args_list
        input_body = json.loads(calls[0].kwargs["data"])
        output_body = json.loads(calls[1].kwargs["data"])
        self.assertEqual(input_body["event"]["properties"]["type"], "input")
        self.assertEqual(input_body["event"]["properties"]["tokens"], 200)
        self.assertEqual(output_body["event"]["properties"]["type"], "output")
        self.assertEqual(output_body["event"]["properties"]["tokens"], 80)

    async def test_async_skips_when_no_subscription_or_zero_tokens(self) -> None:
        self.cb.async_http_handler.post = mock.AsyncMock()
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            await self.cb.async_log_success_event(
                self._sample_kwargs(sub_id=None),
                FakeModelResponse(usage={"prompt_tokens": 10, "completion_tokens": 5}),
                0,
                1,
            )
            await self.cb.async_log_success_event(
                self._sample_kwargs(sub_id="sub-42"),
                FakeModelResponse(usage={"prompt_tokens": 0, "completion_tokens": 0}),
                0,
                1,
            )

        self.cb.async_http_handler.post.assert_not_called()

    async def test_async_swallows_network_errors(self) -> None:
        self.cb.async_http_handler.post = mock.AsyncMock(
            side_effect=RuntimeError("network unreachable")
        )
        with mock.patch.dict(os.environ, BASE_ENV, clear=False):
            # Must not raise
            await self.cb.async_log_success_event(
                self._sample_kwargs(),
                FakeModelResponse(usage={"prompt_tokens": 10, "completion_tokens": 5}),
                0,
                1,
            )


if __name__ == "__main__":
    unittest.main()
