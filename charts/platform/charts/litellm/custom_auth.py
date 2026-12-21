"""
Custom auth function to assign budgets to OpenWebUI end-users.
Works in 'auto' mode - handles OpenWebUI users, falls back to normal auth for others.
Optimized with persistent HTTP connection pooling, in-process DB lookup,
in-flight deduplication, and bounded TTL caching.
"""
import asyncio
import os
import time
from typing import Dict, Optional, Union
import httpx
from fastapi import Request

from litellm.proxy._types import UserAPIKeyAuth

# Get master key from environment
MASTER_KEY = os.environ.get("LITELLM_MASTER_KEY", "")
LITELLM_BASE_URL = os.environ.get("LITELLM_BASE_URL", "http://localhost:4000")
DEFAULT_END_USER_BUDGET_ID = "public_ai_free"

# In-memory TTL cache for verified end-users: user_id -> expiry_timestamp
_USER_CACHE: Dict[str, float] = {}
_CACHE_TTL_SECONDS = 3600  # 1 hour TTL
_CACHE_MAX_ENTRIES = 10000

# Short negative backoff cache for users whose check/create failed, preventing
# repeated per-request lookup/create storms for unprovisionable IDs or transient
# DB/API outages while recovering automatically after expiry.
_FAILED_USER_CACHE: Dict[str, float] = {}
_FAILURE_BACKOFF_SECONDS = 60  # 1 minute backoff

# Per-user in-flight deduplication so concurrent requests on the same pod do not
# issue duplicate lookups or race each other on POST /customer/new.
_INFLIGHT_PROVISIONS: Dict[str, asyncio.Future] = {}

# Bounded timeout for optional in-process Prisma existence checks.
_DB_LOOKUP_TIMEOUT_SECONDS = 2.0

# LiteLLM v1.98+/v1.104+ returns HTTP 404 (type="not_found") from GET /customer/info
# when an end-user row does not exist; older releases returned HTTP 400.
_MISSING_CUSTOMER_STATUS_CODES = frozenset({400, 404})

# Shared persistent async HTTP client
_http_client: Optional[httpx.AsyncClient] = None


def _get_http_client() -> httpx.AsyncClient:
    """Returns a shared, pooled AsyncClient instance."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            timeout=httpx.Timeout(5.0, connect=2.0),
        )
    return _http_client


def _is_entry_active(cache: Dict[str, float], user_id: str) -> bool:
    """Return True if user_id is present in cache and unexpired."""
    now = time.monotonic()
    expiry = cache.get(user_id)
    if expiry is not None:
        if now < expiry:
            return True
        # Expired
        cache.pop(user_id, None)
    return False


def _put_cache_entry(
    cache: Dict[str, float], user_id: str, ttl_seconds: float
) -> None:
    """Insert user_id with TTL and enforce _CACHE_MAX_ENTRIES bound."""
    now = time.monotonic()
    if len(cache) >= _CACHE_MAX_ENTRIES:
        # Prune expired entries
        expired = [uid for uid, exp in cache.items() if exp <= now]
        for uid in expired:
            cache.pop(uid, None)
        # If still over limit, drop oldest entries
        if len(cache) >= _CACHE_MAX_ENTRIES:
            oldest_keys = list(cache.keys())[:1000]
            for uid in oldest_keys:
                cache.pop(uid, None)
    cache[user_id] = now + ttl_seconds


def _is_user_cached(user_id: str) -> bool:
    """Check if user budget is already verified in cache and not expired."""
    return _is_entry_active(_USER_CACHE, user_id)


def _cache_user(user_id: str) -> None:
    """Cache verified user with TTL and enforce max cache size."""
    _FAILED_USER_CACHE.pop(user_id, None)
    _put_cache_entry(_USER_CACHE, user_id, _CACHE_TTL_SECONDS)


def _is_user_in_failure_backoff(user_id: str) -> bool:
    """Check if a recently failed lookup/provision attempt is still in backoff."""
    return _is_entry_active(_FAILED_USER_CACHE, user_id)


def _cache_failed_user(user_id: str) -> None:
    """Briefly cache failed provisioning attempts to prevent retry storms."""
    _put_cache_entry(_FAILED_USER_CACHE, user_id, _FAILURE_BACKOFF_SECONDS)


def _is_already_exists_response(status_code: int, response_text: str) -> bool:
    """Return True when /customer/new reports the customer was created concurrently."""
    if status_code == 409:
        return True
    if status_code == 400:
        lowered = response_text.lower()
        return "already exists" in lowered or "unique constraint" in lowered
    return False


async def _check_customer_exists_in_db(user_id: str) -> Optional[bool]:
    """Check LiteLLM_EndUserTable directly via in-process prisma_client when available.

    Returns True if the customer row exists, False if missing, or None if the
    in-process DB client is unavailable/unusable so the caller falls back to
    GET /customer/info.

    Direct lookup avoids a loopback HTTP round-trip on cache misses and prevents
    LiteLLM's /customer/info handler from logging ERROR tracebacks on every
    brand-new user (customer_endpoints.py + utils.py).
    """
    try:
        from litellm.proxy.proxy_server import prisma_client
    except Exception:
        return None

    if prisma_client is None:
        return None

    try:
        db = getattr(prisma_client, "db", None)
        table = getattr(db, "litellm_endusertable", None)
        lookup = getattr(table, "find_unique", None) or getattr(
            table, "find_first", None
        )
        if not callable(lookup):
            return None

        row = await asyncio.wait_for(
            lookup(where={"user_id": user_id}),
            timeout=_DB_LOOKUP_TIMEOUT_SECONDS,
        )
        return row is not None
    except Exception as e:
        print(
            f"⚠️ In-process customer lookup failed for {user_id}, falling back to HTTP: {e}"
        )
        return None


async def _ensure_end_user_with_budget_uncached(
    user_id: str, user_email: str = ""
) -> bool:
    """Check if customer exists, create with default budget if they don't."""
    try:
        exists = await _check_customer_exists_in_db(user_id)
        if exists is True:
            _cache_user(user_id)
            return True

        client = _get_http_client()

        if exists is None:
            # In-process DB lookup unavailable; fall back to HTTP /customer/info
            info_response = await client.get(
                f"{LITELLM_BASE_URL}/customer/info",
                headers={
                    "Authorization": f"Bearer {MASTER_KEY}",
                },
                params={"end_user_id": user_id},
            )

            if info_response.status_code == 200:
                _cache_user(user_id)
                return True
            if info_response.status_code not in _MISSING_CUSTOMER_STATUS_CODES:
                print(
                    f"⚠️ Error checking customer {user_id}: {info_response.status_code} - {info_response.text}"
                )
                _cache_failed_user(user_id)
                return False

        print(f"📝 Customer {user_id} doesn't exist, creating with budget...")
        # Customer doesn't exist, create them with budget via public API so
        # LiteLLM validates and invalidates auth/end-user caches across replicas.
        create_response = await client.post(
            f"{LITELLM_BASE_URL}/customer/new",
            headers={
                "Authorization": f"Bearer {MASTER_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "user_id": user_id,
                "budget_id": DEFAULT_END_USER_BUDGET_ID,
            },
        )

        if create_response.status_code in (200, 201):
            print(f"✅ Created customer with budget: {user_id}")
            _cache_user(user_id)
            return True

        if _is_already_exists_response(
            create_response.status_code, create_response.text
        ):
            _cache_user(user_id)
            return True

        print(
            f"⚠️ Failed to create customer {user_id}: {create_response.status_code} - {create_response.text}"
        )
        _cache_failed_user(user_id)
        return False

    except Exception as e:
        print(f"❌ Error ensuring customer exists: {str(e)}")
        _cache_failed_user(user_id)
        return False


async def ensure_end_user_with_budget(user_id: str, user_email: str = "") -> bool:
    """Check if customer exists, create with budget if they don't (cached & deduplicated)."""
    if _is_user_cached(user_id):
        return True
    if _is_user_in_failure_backoff(user_id):
        return False

    loop = asyncio.get_running_loop()
    inflight = _INFLIGHT_PROVISIONS.get(user_id)
    if inflight is not None and not inflight.done() and inflight.get_loop() is loop:
        return await asyncio.shield(inflight)

    future: asyncio.Future = loop.create_future()
    _INFLIGHT_PROVISIONS[user_id] = future
    try:
        result = await _ensure_end_user_with_budget_uncached(user_id, user_email)
    except BaseException:
        if not future.done():
            future.set_result(False)
        raise
    else:
        if not future.done():
            future.set_result(result)
        return result
    finally:
        if _INFLIGHT_PROVISIONS.get(user_id) is future:
            _INFLIGHT_PROVISIONS.pop(user_id, None)


async def user_api_key_auth(
    request: Request, api_key: str
) -> Union[UserAPIKeyAuth, str]:
    """
    Custom auth in 'auto' mode:
    - If OpenWebUI headers present: create customer with budget, return api_key for fallback auth
    - If Zuplo headers present: create customer with budget, return api_key for fallback auth
    - If no headers: return api_key for normal LiteLLM auth
    """
    try:
        # Only apply custom auth logic for completion requests
        request_path = (
            str(request.url.path) if hasattr(request.url, "path") else str(request.url)
        )
        if "completions" not in request_path:
            # Not a completion request, skip custom auth
            return api_key

        # Never provision customers on unauthenticated requests with missing API keys
        if not api_key or not str(api_key).strip():
            return api_key

        # Extract user info using .lower() for reliable header parsing
        headers_lower = {k.lower(): v for k, v in request.headers.items()}

        # Check for OpenWebUI headers
        openwebui_user_id = (headers_lower.get("x-openwebui-user-id") or "").strip()
        openwebui_user_email = headers_lower.get("x-openwebui-user-email", "")

        # Check for Zuplo headers
        zuplo_user_id = (headers_lower.get("x-zuplo-user-id") or "").strip()
        zuplo_user_email = headers_lower.get("x-zuplo-user-email", "")

        # Determine user_id and email
        if openwebui_user_id:
            user_id = openwebui_user_id
            user_email = openwebui_user_email
        elif zuplo_user_id:
            user_id = zuplo_user_id
            user_email = zuplo_user_email
        else:
            user_id = None
            user_email = ""

        if user_id:
            # This is an OpenWebUI or Zuplo request - ensure user has budget (cached)
            await ensure_end_user_with_budget(user_id, user_email)
            return api_key
        else:
            # No OpenWebUI or Zuplo headers - let LiteLLM handle normal auth
            return api_key

    except Exception as e:
        print(f"❌ Custom auth error: {str(e)}")
        # On any error, fall back to normal auth
        return api_key


def _install_passthrough_access_group_checks() -> None:
    """
    Hook LiteLLM's RouteChecks so auth=true pass-through endpoints:
    1. Are always enforced for non-admin virtual keys even when custom_auth is enabled in auto mode.
    2. Support `model_info.access_groups` / `access_groups` in pass-through endpoint YAML configs
       (matching `models/**/*.yaml`) in addition to `metadata.allowed_passthrough_routes`.
    """
    try:
        from litellm.proxy._types import LitellmUserRoles
        from litellm.proxy.auth.route_checks import RouteChecks
    except Exception as e:
        print(f"⚠️ Could not import RouteChecks for passthrough access groups: {e}")
        return

    if getattr(RouteChecks, "_publicai_passthrough_hooked", False):
        return

    _orig_check_passthrough = RouteChecks.check_passthrough_route_access
    _orig_should_call_route = RouteChecks.should_call_route

    def _get_endpoint_access_groups(route: str) -> list:
        try:
            from litellm.proxy.proxy_server import general_settings
        except Exception:
            return []

        endpoints = general_settings.get("pass_through_endpoints") or []
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            ep_path = ep.get("path")
            if not isinstance(ep_path, str):
                continue
            normalized_ep = ep_path.rstrip("/") or "/"
            normalized_route = route.rstrip("/") or "/"
            matched = (
                normalized_route == normalized_ep
                or RouteChecks._route_matches_allowed_route(
                    route=route, allowed_route=normalized_ep
                )
            )
            if matched:
                groups = ep.get("access_groups")
                if not groups and isinstance(ep.get("model_info"), dict):
                    groups = ep["model_info"].get("access_groups")
                if isinstance(groups, list):
                    return [str(g) for g in groups]
        return []

    @staticmethod
    def _patched_check_passthrough_route_access(
        route: str, user_api_key_dict: UserAPIKeyAuth
    ) -> bool:
        # 1. Native LiteLLM check (metadata.allowed_passthrough_routes on key or team)
        if _orig_check_passthrough(route=route, user_api_key_dict=user_api_key_dict):
            return True

        # 2. Check access_groups / model_info.access_groups configured on the pass-through endpoint
        endpoint_groups = _get_endpoint_access_groups(route=route)
        if not endpoint_groups:
            return False

        key_models = list(getattr(user_api_key_dict, "models", None) or [])
        team_models = list(getattr(user_api_key_dict, "team_models", None) or [])
        has_team = getattr(user_api_key_dict, "team_id", None) is not None

        if "all-team-models" in key_models or (not key_models and has_team):
            effective_models = team_models
        else:
            effective_models = key_models

        if "all-proxy-models" in effective_models or "*" in effective_models:
            key_allowed = True
        else:
            key_allowed = bool(set(endpoint_groups) & set(effective_models))

        if not key_allowed:
            return False

        if has_team and team_models and effective_models is key_models:
            if "all-proxy-models" not in team_models and "*" not in team_models:
                if not (set(endpoint_groups) & set(team_models)):
                    return False

        return True

    def _get_request_method(request: Optional[Request]) -> Optional[str]:
        getter = getattr(RouteChecks, "get_request_method", None) or getattr(
            RouteChecks, "_get_request_method", None
        )
        if callable(getter):
            return getter(request=request)
        if request is None:
            return None
        try:
            method = request.method
        except (AttributeError, KeyError):
            return None
        return method.upper() if isinstance(method, str) else None

    @staticmethod
    def _patched_should_call_route(
        route: str,
        valid_token: UserAPIKeyAuth,
        request: Optional[Request] = None,
    ):
        result = _orig_should_call_route(
            route=route, valid_token=valid_token, request=request
        )
        if getattr(valid_token, "user_role", None) != LitellmUserRoles.PROXY_ADMIN:
            method = _get_request_method(request)
            if RouteChecks.is_auth_enforced_pass_through_route(
                route=route, method=method
            ):
                RouteChecks._require_auth_pass_through_access(
                    route=route,
                    valid_token=valid_token,
                    jwt_team_allowed_routes=RouteChecks._jwt_team_allowed_routes(
                        valid_token=valid_token
                    ),
                )
        return result

    RouteChecks.check_passthrough_route_access = _patched_check_passthrough_route_access
    RouteChecks.should_call_route = _patched_should_call_route
    RouteChecks._publicai_passthrough_hooked = True


_install_passthrough_access_group_checks()