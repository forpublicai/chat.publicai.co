"""Scoped module loaders and lightweight stubs for LiteLLM glue unit tests.

All ``sys.modules`` overrides are confined to ``mock.patch.dict`` blocks so
importing these tests never pollutes global module state for other test suites.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
import uuid as _stdlib_uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from unittest import mock

LITELLM_CHART_DIR = Path(__file__).resolve().parents[1]
CUSTOM_AUTH_PATH = LITELLM_CHART_DIR / "custom_auth.py"
CUSTOM_LAGO_CALLBACK_PATH = LITELLM_CHART_DIR / "custom_lago_callback.py"


class FakeUserAPIKeyAuth:
    """Minimal stand-in for ``litellm.proxy._types.UserAPIKeyAuth``."""

    def __init__(
        self,
        *,
        models: Optional[list] = None,
        team_models: Optional[list] = None,
        team_id: Optional[str] = None,
        user_role: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> None:
        self.models = models
        self.team_models = team_models
        self.team_id = team_id
        self.user_role = user_role
        self.metadata = metadata or {}


class FakeLitellmUserRoles:
    PROXY_ADMIN = "proxy_admin"
    INTERNAL_USER = "internal_user"
    INTERNAL_USER_VIEW_ONLY = "internal_user_view_only"


class FakeModelResponse(dict):
    """Minimal stand-in for ``litellm.ModelResponse`` with dict + attr usage access."""

    def __init__(self, usage: Optional[Dict[str, int]] = None) -> None:
        super().__init__()
        if usage is not None:
            self["usage"] = usage
            self.usage = usage


class FakeEmbeddingResponse(dict):
    """Minimal stand-in for ``litellm.EmbeddingResponse`` with dict + attr usage access."""

    def __init__(self, usage: Optional[Dict[str, int]] = None) -> None:
        super().__init__()
        if usage is not None:
            self["usage"] = usage
            self.usage = usage


class FakeRequest:
    """Minimal stand-in for ``fastapi.Request``."""

    def __init__(
        self,
        path: str = "/v1/chat/completions",
        headers: Optional[Dict[str, str]] = None,
        method: str = "POST",
    ) -> None:
        self.url = types.SimpleNamespace(path=path)
        self.headers = headers or {}
        self.method = method


def _build_fake_route_checks_class(request_method_style: str = "private") -> type:
    """Create a fresh ``RouteChecks`` stub class for each module load.

    ``request_method_style`` controls which request-method helper exists on the
    stubbed ``RouteChecks`` class:
    - ``"private"``: ``_get_request_method`` only (LiteLLM v1.104.x / deployed image)
    - ``"public"``: ``get_request_method`` only (LiteLLM v1.106+ / main)
    - ``"both"``: both public and private aliases
    - ``"none"``: neither helper present
    """

    def _extract_method(request: Any = None) -> Optional[str]:
        if request is None:
            return None
        try:
            method = request.method
        except (AttributeError, KeyError):
            return None
        return method.upper() if isinstance(method, str) else None

    class FakeRouteChecks:
        native_passthrough_allowed = False
        auth_enforced_routes: set[str] = set()
        auth_enforced_calls: list[dict] = []
        require_calls: list[dict] = []
        should_call_route_calls: list[dict] = []

        @staticmethod
        def check_passthrough_route_access(
            route: str, user_api_key_dict: Any
        ) -> bool:
            return FakeRouteChecks.native_passthrough_allowed

        @staticmethod
        def should_call_route(
            route: str, valid_token: Any, request: Any = None
        ) -> bool:
            FakeRouteChecks.should_call_route_calls.append(
                {"route": route, "valid_token": valid_token, "request": request}
            )
            return True

        @staticmethod
        def _route_matches_allowed_route(route: str, allowed_route: str) -> bool:
            norm_route = route.rstrip("/") or "/"
            norm_allowed = allowed_route.rstrip("/") or "/"
            return norm_route == norm_allowed or norm_route.startswith(
                norm_allowed + "/"
            )

        @staticmethod
        def is_auth_enforced_pass_through_route(
            route: str, method: Optional[str] = None
        ) -> bool:
            FakeRouteChecks.auth_enforced_calls.append(
                {"route": route, "method": method}
            )
            return (route.rstrip("/") or "/") in FakeRouteChecks.auth_enforced_routes

        @staticmethod
        def _jwt_team_allowed_routes(valid_token: Any) -> list:
            return []

        @staticmethod
        def _require_auth_pass_through_access(
            route: str, valid_token: Any, jwt_team_allowed_routes: list
        ) -> None:
            FakeRouteChecks.require_calls.append(
                {
                    "route": route,
                    "valid_token": valid_token,
                    "jwt_team_allowed_routes": jwt_team_allowed_routes,
                }
            )

    if request_method_style in ("public", "both"):
        FakeRouteChecks.get_request_method = staticmethod(_extract_method)
    if request_method_style in ("private", "both"):
        FakeRouteChecks._get_request_method = staticmethod(_extract_method)
    if request_method_style not in ("public", "private", "both", "none"):
        raise ValueError(f"Unsupported request_method_style: {request_method_style!r}")

    return FakeRouteChecks


def _ensure_optional_web_stubs() -> Dict[str, types.ModuleType]:
    """Provide minimal fastapi/httpx stubs only when they are not installed."""
    extra: Dict[str, types.ModuleType] = {}

    try:
        import fastapi  # noqa: F401
    except ImportError:
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Request = FakeRequest
        extra["fastapi"] = fake_fastapi

    try:
        import httpx  # noqa: F401
    except ImportError:
        fake_httpx = types.ModuleType("httpx")

        class _Limits:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class _Timeout:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.args = args
                self.kwargs = kwargs

        class _AsyncClient:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs
                self.is_closed = False

        fake_httpx.Limits = _Limits
        fake_httpx.Timeout = _Timeout
        fake_httpx.AsyncClient = _AsyncClient
        extra["httpx"] = fake_httpx

    return extra


def _build_litellm_stubs(
    general_settings: Optional[Dict[str, Any]] = None,
    *,
    request_method_style: str = "private",
) -> Tuple[Dict[str, types.ModuleType], type, Dict[str, Any]]:
    """Build an isolated tree of fake ``litellm.*`` modules."""
    fake_route_checks = _build_fake_route_checks_class(
        request_method_style=request_method_style
    )
    settings = general_settings if general_settings is not None else {}

    litellm_mod = types.ModuleType("litellm")
    litellm_mod.ModelResponse = FakeModelResponse
    litellm_mod.EmbeddingResponse = FakeEmbeddingResponse

    uuid_mod = types.ModuleType("litellm._uuid")
    uuid_mod.uuid = _stdlib_uuid

    logging_mod = types.ModuleType("litellm._logging")
    logging_mod.verbose_logger = mock.MagicMock()

    integrations_mod = types.ModuleType("litellm.integrations")
    custom_logger_mod = types.ModuleType("litellm.integrations.custom_logger")

    class FakeCustomLogger:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    custom_logger_mod.CustomLogger = FakeCustomLogger

    llms_mod = types.ModuleType("litellm.llms")
    custom_httpx_mod = types.ModuleType("litellm.llms.custom_httpx")
    http_handler_mod = types.ModuleType("litellm.llms.custom_httpx.http_handler")

    class FakeHTTPHandler:
        def __init__(self) -> None:
            self.post = mock.MagicMock()

    class FakeHttpxSpecialProvider:
        LoggingCallback = "logging_callback"

    def fake_get_async_httpx_client(*args: Any, **kwargs: Any) -> mock.MagicMock:
        client = mock.MagicMock()
        client.post = mock.AsyncMock()
        return client

    http_handler_mod.HTTPHandler = FakeHTTPHandler
    http_handler_mod.get_async_httpx_client = fake_get_async_httpx_client
    http_handler_mod.httpxSpecialProvider = FakeHttpxSpecialProvider

    proxy_mod = types.ModuleType("litellm.proxy")
    types_mod = types.ModuleType("litellm.proxy._types")
    types_mod.UserAPIKeyAuth = FakeUserAPIKeyAuth
    types_mod.LitellmUserRoles = FakeLitellmUserRoles

    auth_mod = types.ModuleType("litellm.proxy.auth")
    route_checks_mod = types.ModuleType("litellm.proxy.auth.route_checks")
    route_checks_mod.RouteChecks = fake_route_checks

    proxy_server_mod = types.ModuleType("litellm.proxy.proxy_server")
    proxy_server_mod.general_settings = settings

    modules: Dict[str, types.ModuleType] = {
        "litellm": litellm_mod,
        "litellm._uuid": uuid_mod,
        "litellm._logging": logging_mod,
        "litellm.integrations": integrations_mod,
        "litellm.integrations.custom_logger": custom_logger_mod,
        "litellm.llms": llms_mod,
        "litellm.llms.custom_httpx": custom_httpx_mod,
        "litellm.llms.custom_httpx.http_handler": http_handler_mod,
        "litellm.proxy": proxy_mod,
        "litellm.proxy._types": types_mod,
        "litellm.proxy.auth": auth_mod,
        "litellm.proxy.auth.route_checks": route_checks_mod,
        "litellm.proxy.proxy_server": proxy_server_mod,
    }
    modules.update(_ensure_optional_web_stubs())
    return modules, fake_route_checks, settings


def load_custom_auth(
    *,
    env: Optional[Dict[str, str]] = None,
    general_settings: Optional[Dict[str, Any]] = None,
    request_method_style: str = "private",
) -> Tuple[types.ModuleType, type, Dict[str, types.ModuleType]]:
    """Load a fresh copy of ``custom_auth.py`` with scoped LiteLLM stubs."""
    stub_modules, fake_route_checks, _ = _build_litellm_stubs(
        general_settings, request_method_style=request_method_style
    )
    env_vars = {
        "LITELLM_MASTER_KEY": "sk-test-master",
        "LITELLM_BASE_URL": "http://litellm.test:4000",
        **(env or {}),
    }
    with mock.patch.dict(os.environ, env_vars, clear=False):
        with mock.patch.dict(sys.modules, stub_modules):
            spec = importlib.util.spec_from_file_location(
                "litellm_custom_auth_under_test", CUSTOM_AUTH_PATH
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    return module, fake_route_checks, stub_modules


def load_custom_lago_callback(
    *,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[types.ModuleType, Dict[str, types.ModuleType]]:
    """Load a fresh copy of ``custom_lago_callback.py`` with scoped LiteLLM stubs."""
    stub_modules, _, _ = _build_litellm_stubs()
    env_vars = {
        "LAGO_API_KEY": "lago-test-key",
        "LAGO_API_BASE": "https://lago.test",
        "LAGO_API_EVENT_CODE": "public_ai_models",
        **(env or {}),
    }
    with mock.patch.dict(os.environ, env_vars, clear=False):
        with mock.patch.dict(sys.modules, stub_modules):
            spec = importlib.util.spec_from_file_location(
                "litellm_custom_lago_callback_under_test",
                CUSTOM_LAGO_CALLBACK_PATH,
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    return module, stub_modules
