"""
Custom LiteLLM pre-call callback that enforces model_info.mode compatibility
against the invoked API endpoint before routing to upstream inference providers.

LiteLLM's /v1/chat/completions route does not natively reject deployments whose
model_info.mode is "embedding" or "rerank". Without pre-call enforcement, chat
requests targeting non-chat models (for example Cohere/Cohere-embed-multilingual-v3.0
or Cohere/rerank-v3.5) are forwarded to AWS Bedrock /invoke-with-response-stream,
returning 400 ValidationException, logging router/fallback errors, incrementing
Redis failure counters, and reporting partial-outage deployment state metrics.

This callback checks explicitly configured non-chat modes ("embedding", "rerank")
via the active LiteLLM router (using Router.get_configured_mode() with a fallback
model_list scan for direct backend names) and fails fast with HTTP 400 before
route_request() or any upstream provider call executes. Models without an
explicit restricted mode are unaffected.
"""

from typing import Any, Dict, FrozenSet, List, Optional

from fastapi import HTTPException
from litellm._logging import verbose_logger
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth

MODE_ALLOWED_CALL_TYPES: Dict[str, FrozenSet[str]] = {
    "embedding": frozenset({"embedding", "aembedding"}),
    "rerank": frozenset({"rerank", "arerank"}),
}

MODE_RECOMMENDED_ENDPOINT: Dict[str, str] = {
    "embedding": "/v1/embeddings",
    "rerank": "/v1/rerank",
}

KNOWN_INFERENCE_CALL_TYPES: FrozenSet[str] = frozenset(
    {
        "completion",
        "acompletion",
        "text_completion",
        "atext_completion",
        "embedding",
        "aembedding",
        "rerank",
        "arerank",
        "responses",
        "aresponses",
        "anthropic_messages",
        "agenerate_content",
        "agenerate_content_stream",
        "moderation",
        "amoderation",
        "speech",
        "aspeech",
        "transcription",
        "atranscription",
        "image_generation",
        "aimage_generation",
        "image_edit",
        "aimage_edit",
        "ocr",
        "aocr",
    }
)


def _normalize_str(value: Any) -> Optional[str]:
    raw = getattr(value, "value", value)
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    return normalized or None


def _get_llm_router() -> Any:
    try:
        from litellm.proxy import proxy_server

        return getattr(proxy_server, "llm_router", None)
    except Exception:
        return None


def _resolve_model_alias(llm_router: Any, model_name: str) -> str:
    aliases = getattr(llm_router, "model_group_alias", None)
    if not isinstance(aliases, dict) or not aliases:
        return model_name

    resolved = model_name
    visited = set()
    for _ in range(5):
        if resolved in visited:
            break
        visited.add(resolved)
        next_target = aliases.get(resolved)
        if isinstance(next_target, str) and next_target.strip():
            resolved = next_target.strip()
        else:
            break
    return resolved


def _lookup_configured_mode(
    llm_router: Any, model_name: str, team_id: Optional[str] = None
) -> Optional[str]:
    """Return the normalized explicit model_info.mode for a router model, if set."""
    if llm_router is None or not model_name:
        return None

    candidate = model_name
    if team_id:
        map_team_model = getattr(llm_router, "map_team_model", None)
        if callable(map_team_model):
            try:
                mapped = map_team_model(candidate, team_id)
                if isinstance(mapped, str) and mapped.strip():
                    candidate = mapped.strip()
            except Exception:
                pass

    resolved = _resolve_model_alias(llm_router, candidate)

    # Fast O(1) path provided by LiteLLM Router.get_configured_mode()
    get_configured_mode = getattr(llm_router, "get_configured_mode", None)
    if callable(get_configured_mode):
        mode = _normalize_str(get_configured_mode(resolved))
        if mode is not None:
            return mode
        # If the model group is present in the router index and had no configured
        # mode, return immediately in O(1) without scanning model_list.
        indices = getattr(llm_router, "model_name_to_deployment_indices", None)
        if isinstance(indices, dict) and resolved in indices:
            return None

    # Fallback: match either model_name or direct backend deployment name
    # (litellm_params.model) in llm_router.model_list.
    model_list = getattr(llm_router, "model_list", None)
    if not isinstance(model_list, list):
        return None

    for deployment in model_list:
        if not isinstance(deployment, dict):
            continue
        dep_model_name = deployment.get("model_name")
        litellm_params = deployment.get("litellm_params") or {}
        backend_model = (
            litellm_params.get("model") if isinstance(litellm_params, dict) else None
        )
        if resolved == dep_model_name or resolved == backend_model:
            model_info = deployment.get("model_info")
            if isinstance(model_info, dict):
                mode = _normalize_str(model_info.get("mode"))
                if mode is not None:
                    return mode
    return None


def _extract_requested_models(data: dict, normalized_call_type: str) -> List[str]:
    raw_model = data.get("model")
    if not isinstance(raw_model, str):
        return []
    model_str = raw_model.strip()
    if not model_str:
        return []
    # LiteLLM /v1/chat/completions supports comma-separated batch model routing.
    if normalized_call_type in ("completion", "acompletion") and "," in model_str:
        return [part.strip() for part in model_str.split(",") if part.strip()]
    return [model_str]


def _extract_team_id(
    user_api_key_dict: Optional[UserAPIKeyAuth], data: dict
) -> Optional[str]:
    team_id = getattr(user_api_key_dict, "team_id", None)
    if isinstance(team_id, str) and team_id.strip():
        return team_id.strip()
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        meta_team_id = metadata.get("user_api_key_team_id")
        if isinstance(meta_team_id, str) and meta_team_id.strip():
            return meta_team_id.strip()
    return None


class ModelModeGuardCallback(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: Optional[UserAPIKeyAuth],
        cache: Any,
        data: dict,
        call_type: Optional[str],
    ) -> dict:
        if not isinstance(data, dict):
            return data

        normalized_call_type = _normalize_str(call_type)
        if (
            normalized_call_type is None
            or normalized_call_type not in KNOWN_INFERENCE_CALL_TYPES
        ):
            return data

        models = _extract_requested_models(data, normalized_call_type)
        if not models:
            return data

        try:
            llm_router = _get_llm_router()
            if llm_router is None:
                return data
            team_id = _extract_team_id(user_api_key_dict, data)

            for requested_model in models:
                mode = _lookup_configured_mode(
                    llm_router=llm_router,
                    model_name=requested_model,
                    team_id=team_id,
                )
                if mode is None:
                    continue
                allowed_call_types = MODE_ALLOWED_CALL_TYPES.get(mode)
                if (
                    allowed_call_types is not None
                    and normalized_call_type not in allowed_call_types
                ):
                    endpoint = MODE_RECOMMENDED_ENDPOINT.get(mode, f"the {mode} endpoint")
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": {
                                "message": (
                                    f"Model '{requested_model}' is configured with "
                                    f"mode '{mode}' and does not support "
                                    f"'{normalized_call_type}' requests. "
                                    f"Use {endpoint} instead."
                                ),
                                "type": "invalid_request_error",
                                "param": "model",
                                "code": "unsupported_model_mode",
                            }
                        },
                    )
        except HTTPException:
            raise
        except Exception as e:
            verbose_logger.error(f"Error in ModelModeGuardCallback pre-call hook: {e}")

        return data


model_mode_guard_callback = ModelModeGuardCallback()
