"""
Custom LiteLLM deployment-layer compatibility callback.

Addresses two deployment-level incompatibilities in LiteLLM / upstream providers:

1. Infomaniak ``response_format`` compatibility (``async_pre_call_deployment_hook``):
   Infomaniak's OpenAI-compatible gateway (``https://api.infomaniak.com/...``)
   enforces ``validation_rule_response_format_types_blacklist``, rejecting both
   ``response_format.type == "json_object"`` and ``response_format.type == "text"``
   with HTTP 400 and accepting only ``"json_schema"`` (or an omitted
   ``response_format`` for plain text). Because ``swiss-ai/apertus-v1.5-70b`` is
   load-balanced across Infomaniak and Phoeniqs (which supports ``json_object``
   and ``text`` natively) and ``swiss-ai/apertus-70b-instruct`` is hosted on
   Infomaniak, this hook runs *after* router deployment selection so only
   requests dispatched to Infomaniak are normalized:
     - ``{"type": "json_object"}`` -> unconstrained ``json_schema`` object
       (preserving any custom ``response_schema`` dict if provided)
     - ``{"type": "text"}`` -> ``response_format`` omitted
     - ``{"type": "json_schema", ...}`` -> passed through unchanged
   Caller dicts are never mutated in place so retries to sibling deployments
   receive the original payload.

2. Stale ``litellm_deployment_state`` cooldown gauge reconciliation
   (``async_log_success_event`` / ``log_success_event``):
   LiteLLM's ``router_utils/cooldown_callbacks.py`` sets
   ``litellm_deployment_state = 2`` using ``litellm_model_name = deployment["model_name"]``
   (the model group) and ``litellm.get_api_base(...)``, whereas
   ``PrometheusLogger.set_deployment_healthy`` sets ``litellm_deployment_state = 0``
   using the provider-stripped backend model name and ``standard_logging_object["api_base"]``.
   Whenever ``model_name`` differs from the backend model name (or ``api_base``
   differs), a single transient 429/cooldown leaves an orphaned ``2.0`` gauge
   series pinned forever on that pod until restart, falsely firing outage alerts.
   On any successful response for a deployment ``model_id``, this callback resets
   any non-zero ``litellm_deployment_state`` gauge series sharing that ``model_id``
   back to ``0.0`` without creating new Prometheus series.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlparse

import litellm
from litellm._logging import verbose_logger
from litellm.integrations.custom_logger import CustomLogger

CHAT_COMPLETION_CALL_TYPES: FrozenSet[str] = frozenset(
    {
        "completion",
        "acompletion",
    }
)

INFOMANIAK_DOMAIN = "infomaniak.com"

UNCONSTRAINED_JSON_OBJECT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": True,
}


def _normalize_str(value: Any) -> Optional[str]:
    raw = getattr(value, "value", value)
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    return normalized or None


def is_infomaniak_api_base(api_base: Any) -> bool:
    """Return True if *api_base* is an HTTP(S) URL whose host is *.infomaniak.com."""
    if not isinstance(api_base, str):
        return False
    candidate = api_base.strip()
    if not candidate:
        return False
    try:
        parsed = urlparse(candidate)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    return hostname == INFOMANIAK_DOMAIN or hostname.endswith(f".{INFOMANIAK_DOMAIN}")


def _extract_deployment_api_base(kwargs: Dict[str, Any]) -> Optional[str]:
    """Extract the selected deployment's api_base from deployment hook kwargs."""
    for key in ("api_base", "base_url"):
        val = kwargs.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    litellm_params = kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        for key in ("api_base", "base_url"):
            val = litellm_params.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    logging_obj = kwargs.get("litellm_logging_obj")
    if logging_obj is not None:
        log_params = getattr(logging_obj, "litellm_params", None)
        if isinstance(log_params, dict):
            for key in ("api_base", "base_url"):
                val = log_params.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()

    return None


def normalize_infomaniak_response_format(
    response_format: Any,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    Normalize a ``response_format`` value for Infomaniak's chat completions API.

    Returns ``(changed, replacement)`` where:
    - ``(False, None)`` means leave ``response_format`` untouched.
    - ``(True, None)`` means omit ``response_format`` entirely (used for ``type="text"``).
    - ``(True, dict)`` means replace ``response_format`` with the returned dict.
    """
    if not isinstance(response_format, dict):
        return False, None

    rf_type = _normalize_str(response_format.get("type"))
    if rf_type == "json_object":
        raw_schema = response_format.get("response_schema")
        schema = (
            copy.deepcopy(raw_schema)
            if isinstance(raw_schema, dict) and raw_schema
            else copy.deepcopy(UNCONSTRAINED_JSON_OBJECT_SCHEMA)
        )
        return True, {
            "type": "json_schema",
            "json_schema": {
                "name": "json_object",
                "strict": False,
                "schema": schema,
            },
        }

    if rf_type == "text":
        return True, None

    return False, None


def _extract_model_id(kwargs: Dict[str, Any]) -> Optional[str]:
    """Extract the deployment ``model_id`` from LiteLLM success callback kwargs."""
    standard_logging_object = kwargs.get("standard_logging_object")
    if isinstance(standard_logging_object, dict):
        model_id = standard_logging_object.get("model_id")
        if isinstance(model_id, str) and model_id.strip():
            return model_id.strip()

    litellm_params = kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        metadata = litellm_params.get("metadata")
        if isinstance(metadata, dict):
            model_info = metadata.get("model_info")
            if isinstance(model_info, dict):
                model_id = model_info.get("id")
                if isinstance(model_id, str) and model_id.strip():
                    return model_id.strip()
        model_info = litellm_params.get("model_info")
        if isinstance(model_info, dict):
            model_id = model_info.get("id")
            if isinstance(model_id, str) and model_id.strip():
                return model_id.strip()

    return None


def _sanitize_label_value(value: str) -> str:
    try:
        from litellm.types.integrations.prometheus import (
            sanitize_prometheus_label_value,
        )

        sanitized = sanitize_prometheus_label_value(value)
        return sanitized if isinstance(sanitized, str) else str(value)
    except Exception:
        return str(value)


def _find_prometheus_loggers() -> List[Any]:
    """Locate initialized PrometheusLogger callback instances without importing side effects."""
    found: List[Any] = []
    seen_ids = set()

    try:
        from litellm.router_utils.cooldown_callbacks import (
            get_prometheus_logger_from_callbacks,
        )

        logger = get_prometheus_logger_from_callbacks()
        if logger is not None and id(logger) not in seen_ids:
            seen_ids.add(id(logger))
            found.append(logger)
    except Exception:
        pass

    for attr_name in ("_async_success_callback", "callbacks", "success_callback"):
        cb_list = getattr(litellm, attr_name, None)
        if not isinstance(cb_list, (list, tuple)):
            continue
        for cb in cb_list:
            if cb is None or id(cb) in seen_ids:
                continue
            if hasattr(cb, "litellm_deployment_state"):
                seen_ids.add(id(cb))
                found.append(cb)

    return found


def reconcile_deployment_state_healthy(kwargs: Dict[str, Any]) -> int:
    """
    Reset any non-zero ``litellm_deployment_state`` Prometheus gauge children
    for the succeeded deployment's ``model_id`` back to ``0.0``.

    Returns the number of stale gauge series reset.
    """
    if not isinstance(kwargs, dict):
        return 0

    model_id = _extract_model_id(kwargs)
    if not model_id:
        return 0

    target_ids = {model_id, _sanitize_label_value(model_id)}
    reset_count = 0

    for prom_logger in _find_prometheus_loggers():
        gauge = getattr(prom_logger, "litellm_deployment_state", None)
        if gauge is None:
            continue
        labelnames = getattr(gauge, "_labelnames", None)
        metrics = getattr(gauge, "_metrics", None)
        if not isinstance(labelnames, (tuple, list)) or not isinstance(metrics, dict):
            continue
        try:
            model_id_idx = labelnames.index("model_id")
        except ValueError:
            continue

        lock = getattr(gauge, "_lock", None)
        if lock is not None:
            with lock:
                matching_children = [
                    child
                    for label_values, child in metrics.items()
                    if len(label_values) > model_id_idx
                    and label_values[model_id_idx] in target_ids
                ]
        else:
            matching_children = [
                child
                for label_values, child in list(metrics.items())
                if len(label_values) > model_id_idx
                and label_values[model_id_idx] in target_ids
            ]

        for child in matching_children:
            value_holder = getattr(child, "_value", None)
            current_val: Optional[float] = None
            if value_holder is not None and callable(getattr(value_holder, "get", None)):
                try:
                    current_val = float(value_holder.get())
                except Exception:
                    current_val = None
            if current_val is None or current_val != 0.0:
                child.set(0.0)
                reset_count += 1

    return reset_count


class DeploymentCompatCallback(CustomLogger):
    async def async_pre_call_deployment_hook(
        self, kwargs: dict, call_type: Any
    ) -> Optional[dict]:
        if not isinstance(kwargs, dict):
            return None

        normalized_call_type = _normalize_str(call_type)
        if normalized_call_type not in CHAT_COMPLETION_CALL_TYPES:
            return None

        try:
            api_base = _extract_deployment_api_base(kwargs)
            if not is_infomaniak_api_base(api_base):
                return None

            modified_kwargs: Optional[Dict[str, Any]] = None

            if "response_format" in kwargs:
                changed, replacement = normalize_infomaniak_response_format(
                    kwargs.get("response_format")
                )
                if changed:
                    modified_kwargs = dict(kwargs)
                    if replacement is None:
                        modified_kwargs.pop("response_format", None)
                    else:
                        modified_kwargs["response_format"] = replacement

            extra_body = (modified_kwargs or kwargs).get("extra_body")
            if isinstance(extra_body, dict) and "response_format" in extra_body:
                changed, replacement = normalize_infomaniak_response_format(
                    extra_body.get("response_format")
                )
                if changed:
                    if modified_kwargs is None:
                        modified_kwargs = dict(kwargs)
                    new_extra_body = dict(extra_body)
                    if replacement is None:
                        new_extra_body.pop("response_format", None)
                    else:
                        new_extra_body["response_format"] = replacement
                    if new_extra_body:
                        modified_kwargs["extra_body"] = new_extra_body
                    else:
                        modified_kwargs.pop("extra_body", None)

            return modified_kwargs
        except Exception as e:
            verbose_logger.error(
                f"Error in DeploymentCompatCallback pre-call deployment hook: {e}"
            )
            return None

    async def async_log_success_event(
        self, kwargs, response_obj, start_time, end_time
    ) -> None:
        try:
            reconcile_deployment_state_healthy(kwargs)
        except Exception as e:
            verbose_logger.error(
                f"Error in DeploymentCompatCallback async_log_success_event: {e}"
            )

    def log_success_event(
        self, kwargs, response_obj, start_time, end_time
    ) -> None:
        try:
            reconcile_deployment_state_healthy(kwargs)
        except Exception as e:
            verbose_logger.error(
                f"Error in DeploymentCompatCallback log_success_event: {e}"
            )


deployment_compat_callback = DeploymentCompatCallback()
