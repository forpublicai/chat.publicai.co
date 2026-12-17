#!/usr/bin/env python3
"""Unit tests for charts/platform/charts/litellm/custom_auth.py."""

from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

from _stubs import (
    FakeLitellmUserRoles,
    FakeRequest,
    FakeUserAPIKeyAuth,
    load_custom_auth,
)


def _fake_response(status_code: int, text: str = "") -> types.SimpleNamespace:
    return types.SimpleNamespace(status_code=status_code, text=text)


class TestHttpClientPooling(unittest.TestCase):
    def setUp(self) -> None:
        self.mod, _, _ = load_custom_auth()
        self.mod._http_client = None

    def test_reuses_open_client_and_recreates_when_closed(self) -> None:
        first = mock.MagicMock(is_closed=False)
        second = mock.MagicMock(is_closed=False)

        with mock.patch.object(
            self.mod.httpx, "AsyncClient", side_effect=[first, second]
        ) as async_client_cls:
            self.assertIs(self.mod._get_http_client(), first)
            self.assertIs(self.mod._get_http_client(), first)
            self.assertEqual(async_client_cls.call_count, 1)

            first.is_closed = True
            self.assertIs(self.mod._get_http_client(), second)
            self.assertEqual(async_client_cls.call_count, 2)


class TestUserTtlCache(unittest.TestCase):
    def setUp(self) -> None:
        self.mod, _, _ = load_custom_auth()
        self.mod._USER_CACHE.clear()

    def test_cache_hit_and_ttl_expiration(self) -> None:
        with mock.patch.object(self.mod.time, "monotonic", return_value=1000.0):
            self.mod._cache_user("user-1")
            self.assertTrue(self.mod._is_user_cached("user-1"))

        with mock.patch.object(
            self.mod.time,
            "monotonic",
            return_value=1000.0 + self.mod._CACHE_TTL_SECONDS - 1.0,
        ):
            self.assertTrue(self.mod._is_user_cached("user-1"))

        with mock.patch.object(
            self.mod.time,
            "monotonic",
            return_value=1000.0 + self.mod._CACHE_TTL_SECONDS,
        ):
            self.assertFalse(self.mod._is_user_cached("user-1"))
            self.assertNotIn("user-1", self.mod._USER_CACHE)

    def test_cache_prunes_expired_entries_before_evicting_active(self) -> None:
        self.mod._CACHE_MAX_ENTRIES = 3
        self.mod._USER_CACHE["expired-a"] = 50.0
        self.mod._USER_CACHE["expired-b"] = 90.0
        self.mod._USER_CACHE["active-c"] = 500.0

        with mock.patch.object(self.mod.time, "monotonic", return_value=100.0):
            self.mod._cache_user("new-d")

        self.assertNotIn("expired-a", self.mod._USER_CACHE)
        self.assertNotIn("expired-b", self.mod._USER_CACHE)
        self.assertIn("active-c", self.mod._USER_CACHE)
        self.assertIn("new-d", self.mod._USER_CACHE)

    def test_cache_evicts_oldest_when_all_entries_still_live(self) -> None:
        self.mod._CACHE_MAX_ENTRIES = 2
        self.mod._USER_CACHE["oldest-1"] = 500.0
        self.mod._USER_CACHE["oldest-2"] = 500.0

        with mock.patch.object(self.mod.time, "monotonic", return_value=100.0):
            self.mod._cache_user("new-3")

        self.assertNotIn("oldest-1", self.mod._USER_CACHE)
        self.assertNotIn("oldest-2", self.mod._USER_CACHE)
        self.assertIn("new-3", self.mod._USER_CACHE)


class TestEnsureEndUserWithBudget(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mod, _, _ = load_custom_auth()
        self.mod._USER_CACHE.clear()
        self.client = mock.MagicMock()
        self.client.is_closed = False
        self.client.get = mock.AsyncMock()
        self.client.post = mock.AsyncMock()
        self.mod._http_client = self.client

    async def test_cached_user_skips_http_calls(self) -> None:
        self.mod._cache_user("cached-user")

        ok = await self.mod.ensure_end_user_with_budget("cached-user")

        self.assertTrue(ok)
        self.client.get.assert_not_called()
        self.client.post.assert_not_called()

    async def test_existing_customer_returns_true_and_caches(self) -> None:
        self.client.get.return_value = _fake_response(200)

        ok = await self.mod.ensure_end_user_with_budget("existing-user")

        self.assertTrue(ok)
        self.client.get.assert_awaited_once_with(
            "http://litellm.test:4000/customer/info",
            headers={"Authorization": "Bearer sk-test-master"},
            params={"end_user_id": "existing-user"},
        )
        self.client.post.assert_not_called()
        self.assertTrue(self.mod._is_user_cached("existing-user"))

    async def test_missing_customer_is_created_with_free_budget_and_cached(self) -> None:
        for create_status in (200, 201):
            with self.subTest(create_status=create_status):
                self.mod._USER_CACHE.clear()
                self.client.get.reset_mock()
                self.client.post.reset_mock()
                self.client.get.return_value = _fake_response(400, "not found")
                self.client.post.return_value = _fake_response(create_status)

                ok = await self.mod.ensure_end_user_with_budget("new-user")

                self.assertTrue(ok)
                self.client.post.assert_awaited_once_with(
                    "http://litellm.test:4000/customer/new",
                    headers={
                        "Authorization": "Bearer sk-test-master",
                        "Content-Type": "application/json",
                    },
                    json={"user_id": "new-user", "budget_id": "public_ai_free"},
                )
                self.assertTrue(self.mod._is_user_cached("new-user"))

    async def test_create_failure_returns_false_without_caching(self) -> None:
        self.client.get.return_value = _fake_response(400, "not found")
        self.client.post.return_value = _fake_response(500, "db error")

        ok = await self.mod.ensure_end_user_with_budget("bad-create")

        self.assertFalse(ok)
        self.assertFalse(self.mod._is_user_cached("bad-create"))

    async def test_unexpected_info_status_returns_false_without_caching(self) -> None:
        self.client.get.return_value = _fake_response(503, "unavailable")

        ok = await self.mod.ensure_end_user_with_budget("err-user")

        self.assertFalse(ok)
        self.client.post.assert_not_called()
        self.assertFalse(self.mod._is_user_cached("err-user"))

    async def test_network_error_fails_closed_without_raising(self) -> None:
        self.client.get.side_effect = RuntimeError("connection timeout")

        ok = await self.mod.ensure_end_user_with_budget("timeout-user")

        self.assertFalse(ok)
        self.assertFalse(self.mod._is_user_cached("timeout-user"))


class TestUserApiKeyAuth(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mod, _, _ = load_custom_auth()
        self.mod._USER_CACHE.clear()

    async def test_non_completion_path_skips_provisioning(self) -> None:
        req = FakeRequest(
            path="/v1/models",
            headers={"X-OpenWebUI-User-Id": "u-1"},
        )
        with mock.patch.object(
            self.mod, "ensure_end_user_with_budget", new_callable=mock.AsyncMock
        ) as ensure_mock:
            result = await self.mod.user_api_key_auth(req, "sk-user-key")

        self.assertEqual(result, "sk-user-key")
        ensure_mock.assert_not_called()

    async def test_openwebui_headers_case_insensitive(self) -> None:
        req = FakeRequest(
            path="/v1/chat/completions",
            headers={
                "X-OpenWebUI-User-Id": "ow-123",
                "X-OpenWebUI-User-Email": "alice@example.org",
            },
        )
        with mock.patch.object(
            self.mod, "ensure_end_user_with_budget", new_callable=mock.AsyncMock
        ) as ensure_mock:
            result = await self.mod.user_api_key_auth(req, "sk-user-key")

        self.assertEqual(result, "sk-user-key")
        ensure_mock.assert_awaited_once_with("ow-123", "alice@example.org")

    async def test_zuplo_headers_used_when_openwebui_absent(self) -> None:
        req = FakeRequest(
            path="/v1/completions",
            headers={
                "X-Zuplo-User-Id": "zp-456",
                "X-Zuplo-User-Email": "bob@example.org",
            },
        )
        with mock.patch.object(
            self.mod, "ensure_end_user_with_budget", new_callable=mock.AsyncMock
        ) as ensure_mock:
            result = await self.mod.user_api_key_auth(req, "sk-user-key")

        self.assertEqual(result, "sk-user-key")
        ensure_mock.assert_awaited_once_with("zp-456", "bob@example.org")

    async def test_openwebui_header_takes_precedence_over_zuplo(self) -> None:
        req = FakeRequest(
            path="/v1/chat/completions",
            headers={
                "x-openwebui-user-id": "ow-first",
                "x-openwebui-user-email": "ow@example.org",
                "x-zuplo-user-id": "zp-second",
                "x-zuplo-user-email": "zp@example.org",
            },
        )
        with mock.patch.object(
            self.mod, "ensure_end_user_with_budget", new_callable=mock.AsyncMock
        ) as ensure_mock:
            result = await self.mod.user_api_key_auth(req, "sk-user-key")

        self.assertEqual(result, "sk-user-key")
        ensure_mock.assert_awaited_once_with("ow-first", "ow@example.org")

    async def test_no_user_headers_falls_back_to_api_key(self) -> None:
        req = FakeRequest(path="/v1/chat/completions", headers={})
        with mock.patch.object(
            self.mod, "ensure_end_user_with_budget", new_callable=mock.AsyncMock
        ) as ensure_mock:
            result = await self.mod.user_api_key_auth(req, "sk-user-key")

        self.assertEqual(result, "sk-user-key")
        ensure_mock.assert_not_called()

    async def test_unexpected_error_falls_back_to_api_key(self) -> None:
        broken_req = types.SimpleNamespace(url=None, headers=None)
        result = await self.mod.user_api_key_auth(broken_req, "sk-fallback")
        self.assertEqual(result, "sk-fallback")


class TestPassthroughAccessGroupChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.general_settings = {
            "pass_through_endpoints": [
                {
                    "path": "/potluck/v1",
                    "access_groups": ["potluck", "alpha-public"],
                },
                {
                    "path": "/nested-group/v1/",
                    "model_info": {"access_groups": ["special-group"]},
                },
            ]
        }
        self.mod, self.route_checks, self.stub_modules = load_custom_auth(
            general_settings=self.general_settings
        )

    def test_hook_is_idempotent(self) -> None:
        self.assertTrue(getattr(self.route_checks, "_publicai_passthrough_hooked", False))
        before_check = self.route_checks.check_passthrough_route_access
        before_should = self.route_checks.should_call_route

        with mock.patch.dict(sys.modules, self.stub_modules):
            self.mod._install_passthrough_access_group_checks()

        self.assertIs(self.route_checks.check_passthrough_route_access, before_check)
        self.assertIs(self.route_checks.should_call_route, before_should)

    def test_native_passthrough_allow_short_circuits(self) -> None:
        self.route_checks.native_passthrough_allowed = True
        key = FakeUserAPIKeyAuth(models=[])

        with mock.patch.dict(sys.modules, self.stub_modules):
            allowed = self.route_checks.check_passthrough_route_access(
                route="/unconfigured/route", user_api_key_dict=key
            )

        self.assertTrue(allowed)

    def test_access_groups_match_top_level_and_model_info(self) -> None:
        with mock.patch.dict(sys.modules, self.stub_modules):
            self.assertTrue(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1/chat/completions",
                    user_api_key_dict=FakeUserAPIKeyAuth(models=["potluck"]),
                )
            )
            self.assertTrue(
                self.route_checks.check_passthrough_route_access(
                    route="/nested-group/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(models=["special-group"]),
                )
            )
            self.assertFalse(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1/chat/completions",
                    user_api_key_dict=FakeUserAPIKeyAuth(models=["api"]),
                )
            )
            self.assertFalse(
                self.route_checks.check_passthrough_route_access(
                    route="/unknown/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(models=["potluck"]),
                )
            )

    def test_wildcard_models_grant_passthrough_access(self) -> None:
        with mock.patch.dict(sys.modules, self.stub_modules):
            for wildcard in ("*", "all-proxy-models"):
                with self.subTest(wildcard=wildcard):
                    self.assertTrue(
                        self.route_checks.check_passthrough_route_access(
                            route="/potluck/v1",
                            user_api_key_dict=FakeUserAPIKeyAuth(models=[wildcard]),
                        )
                    )

    def test_team_model_scoping_rules(self) -> None:
        with mock.patch.dict(sys.modules, self.stub_modules):
            # all-team-models delegates to team_models
            self.assertTrue(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(
                        team_id="team-1",
                        models=["all-team-models"],
                        team_models=["potluck"],
                    ),
                )
            )
            # Empty key models with team_id delegates to team_models
            self.assertTrue(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(
                        team_id="team-1",
                        models=[],
                        team_models=["alpha-public"],
                    ),
                )
            )
            # Explicit key models + restrictive team_models requires both to match
            self.assertFalse(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(
                        team_id="team-1",
                        models=["potluck"],
                        team_models=["api"],
                    ),
                )
            )
            # Explicit key models + wildcard team_models is allowed
            self.assertTrue(
                self.route_checks.check_passthrough_route_access(
                    route="/potluck/v1",
                    user_api_key_dict=FakeUserAPIKeyAuth(
                        team_id="team-1",
                        models=["potluck"],
                        team_models=["all-proxy-models"],
                    ),
                )
            )

    def test_should_call_route_enforces_passthrough_for_non_admins_only(self) -> None:
        self.route_checks.auth_enforced_routes = {"/potluck/v1"}
        req = FakeRequest(path="/potluck/v1", method="POST")

        with mock.patch.dict(sys.modules, self.stub_modules):
            # Non-admin on auth-enforced passthrough route -> enforcement called
            non_admin = FakeUserAPIKeyAuth(user_role=FakeLitellmUserRoles.INTERNAL_USER)
            self.route_checks.should_call_route(
                route="/potluck/v1", valid_token=non_admin, request=req
            )
            self.assertEqual(len(self.route_checks.require_calls), 1)

            # Proxy admin on same route -> enforcement skipped
            admin = FakeUserAPIKeyAuth(user_role=FakeLitellmUserRoles.PROXY_ADMIN)
            self.route_checks.should_call_route(
                route="/potluck/v1", valid_token=admin, request=req
            )
            self.assertEqual(len(self.route_checks.require_calls), 1)

            # Non-admin on non-enforced route -> enforcement skipped
            self.route_checks.should_call_route(
                route="/v1/chat/completions", valid_token=non_admin, request=req
            )
            self.assertEqual(len(self.route_checks.require_calls), 1)

    def test_should_call_route_supports_legacy_private_get_request_method(self) -> None:
        _, route_checks, stub_modules = load_custom_auth(
            general_settings=self.general_settings,
            request_method_style="private",
        )
        self.assertFalse(hasattr(route_checks, "get_request_method"))
        self.assertTrue(hasattr(route_checks, "_get_request_method"))
        route_checks.auth_enforced_routes = {"/potluck/v1"}

        public_token = FakeUserAPIKeyAuth(
            user_role=FakeLitellmUserRoles.INTERNAL_USER_VIEW_ONLY
        )
        with mock.patch.dict(sys.modules, stub_modules):
            for public_route in ("/routes", "/test", "/public/v1/model_hub", "/config/yaml"):
                self.assertTrue(
                    route_checks.should_call_route(
                        route=public_route,
                        valid_token=public_token,
                        request=FakeRequest(path=public_route, method="get"),
                    )
                )
            self.assertEqual(len(route_checks.require_calls), 0)
            self.assertEqual(
                [c["method"] for c in route_checks.auth_enforced_calls],
                ["GET", "GET", "GET", "GET"],
            )

            non_admin = FakeUserAPIKeyAuth(
                user_role=FakeLitellmUserRoles.INTERNAL_USER
            )
            route_checks.should_call_route(
                route="/potluck/v1",
                valid_token=non_admin,
                request=FakeRequest(path="/potluck/v1", method="post"),
            )
            self.assertEqual(len(route_checks.require_calls), 1)
            self.assertEqual(route_checks.auth_enforced_calls[-1]["method"], "POST")

    def test_should_call_route_supports_public_get_request_method(self) -> None:
        _, route_checks, stub_modules = load_custom_auth(
            general_settings=self.general_settings,
            request_method_style="public",
        )
        self.assertTrue(hasattr(route_checks, "get_request_method"))
        self.assertFalse(hasattr(route_checks, "_get_request_method"))
        route_checks.auth_enforced_routes = {"/potluck/v1"}

        non_admin = FakeUserAPIKeyAuth(user_role=FakeLitellmUserRoles.INTERNAL_USER)
        with mock.patch.dict(sys.modules, stub_modules):
            route_checks.should_call_route(
                route="/potluck/v1",
                valid_token=non_admin,
                request=FakeRequest(path="/potluck/v1", method="post"),
            )
        self.assertEqual(len(route_checks.require_calls), 1)
        self.assertEqual(route_checks.auth_enforced_calls[-1]["method"], "POST")

    def test_should_call_route_falls_back_when_method_helpers_absent(self) -> None:
        _, route_checks, stub_modules = load_custom_auth(
            general_settings=self.general_settings,
            request_method_style="none",
        )
        self.assertFalse(hasattr(route_checks, "get_request_method"))
        self.assertFalse(hasattr(route_checks, "_get_request_method"))
        route_checks.auth_enforced_routes = {"/potluck/v1"}

        class _KeyErrorMethodRequest:
            @property
            def method(self) -> str:
                raise KeyError("method")

        non_admin = FakeUserAPIKeyAuth(user_role=FakeLitellmUserRoles.INTERNAL_USER)
        with mock.patch.dict(sys.modules, stub_modules):
            route_checks.should_call_route(
                route="/potluck/v1",
                valid_token=non_admin,
                request=FakeRequest(path="/potluck/v1", method="post"),
            )
            route_checks.should_call_route(
                route="/routes",
                valid_token=non_admin,
                request=None,
            )
            route_checks.should_call_route(
                route="/routes",
                valid_token=non_admin,
                request=_KeyErrorMethodRequest(),
            )
            route_checks.should_call_route(
                route="/routes",
                valid_token=non_admin,
                request=types.SimpleNamespace(method=123),
            )
        self.assertEqual(len(route_checks.require_calls), 1)
        self.assertEqual(
            [c["method"] for c in route_checks.auth_enforced_calls],
            ["POST", None, None, None],
        )


if __name__ == "__main__":
    unittest.main()
