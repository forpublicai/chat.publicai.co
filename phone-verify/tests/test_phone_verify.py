#!/usr/bin/env python3
"""Unit tests for the Public AI phone verification gate service."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from config import Settings  # noqa: E402


def _make_settings(**overrides) -> Settings:
    defaults = dict(
        public_base_url="https://verify.publicai.co",
        chat_url="https://chat.publicai.co",
        openid_provider_url="https://cognito-idp.eu-central-2.amazonaws.com/eu-central-2_TEST/.well-known/openid-configuration",
        oauth_client_id="test-client-id",
        oauth_client_secret="test-client-secret",
        database_url="postgresql://openwebui_app:pass@db.local:5432/openwebui",
        aws_region="eu-central-2",
        sms_region="eu-central-2",
        dynamodb_table="prod-publicai-phone-verify",
        sms_configuration_set="prod-publicai-phone-verify-sms",
        sms_origination_identity="",
        sms_max_price_usd="0.20",
        sms_dry_run=False,
        turnstile_site_key="site-key-123",
        turnstile_secret_key="secret-key-456",
        phone_hash_pepper="super-secret-pepper-value",
        session_secret="super-secret-session-value",
        allowed_countries=frozenset(),
        blocked_countries=frozenset(),
        otp_ttl_seconds=600,
        otp_max_attempts=3,
        resend_cooldown_seconds=60,
        max_sends_per_user_24h=3,
        max_sends_per_ip_1h=5,
        max_sends_per_phone_24h=3,
        session_ttl_seconds=1800,
        trust_proxy_headers=True,
    )
    defaults.update(overrides)
    return Settings(**defaults)


class FakeDynamoClient:
    """In-memory mock of boto3 DynamoDB low-level client supporting TTL/transactions."""

    def __init__(self):
        self.items: dict[str, dict] = {}

    def get_item(self, TableName, Key, ConsistentRead=False):
        pk = Key["pk"]["S"]
        item = self.items.get(pk)
        return {"Item": dict(item)} if item is not None else {}

    def put_item(self, TableName, Item):
        self.items[Item["pk"]["S"]] = dict(Item)
        return {}

    def delete_item(self, TableName, Key):
        self.items.pop(Key["pk"]["S"], None)
        return {}

    def update_item(
        self,
        TableName,
        Key,
        UpdateExpression,
        ExpressionAttributeValues,
        ExpressionAttributeNames=None,
        ReturnValues="NONE",
    ):
        pk = Key["pk"]["S"]
        item = self.items.setdefault(pk, {"pk": {"S": pk}})
        inc = int(ExpressionAttributeValues[":inc"]["N"])
        if "ADD #cnt :inc" in UpdateExpression:
            cur = int(item.get("count", {"N": "0"})["N"]) + inc
            item["count"] = {"N": str(cur)}
            if ":ttl" in ExpressionAttributeValues and "ttl" not in item:
                item["ttl"] = ExpressionAttributeValues[":ttl"]
            return {"Attributes": {"count": {"N": str(cur)}}}
        if "ADD attempts :inc" in UpdateExpression:
            cur = int(item.get("attempts", {"N": "0"})["N"]) + inc
            item["attempts"] = {"N": str(cur)}
            return {"Attributes": {"attempts": {"N": str(cur)}}}
        raise NotImplementedError(UpdateExpression)

    def transact_write_items(self, TransactItems):
        from botocore.exceptions import ClientError

        reasons = []
        failed = False
        for entry in TransactItems:
            if "Put" in entry:
                put = entry["Put"]
                pk = put["Item"]["pk"]["S"]
                if put.get("ConditionExpression") == "attribute_not_exists(pk)" and pk in self.items:
                    reasons.append({"Code": "ConditionalCheckFailed"})
                    failed = True
                else:
                    reasons.append({"Code": "None"})
            else:
                reasons.append({"Code": "None"})
        if failed:
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "Transaction cancelled"},
                    "CancellationReasons": reasons,
                },
                "TransactWriteItems",
            )
        for entry in TransactItems:
            if "Put" in entry:
                item = entry["Put"]["Item"]
                self.items[item["pk"]["S"]] = dict(item)
            elif "Delete" in entry:
                pk = entry["Delete"]["Key"]["pk"]["S"]
                self.items.pop(pk, None)
        return {}


class FakeSMSClient:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_otp(self, e164_phone: str, code: str) -> str:
        self.sent.append((e164_phone, code))
        return f"msg-{len(self.sent)}"


class FakePromoter:
    def __init__(self, roles: dict[str, str] | None = None):
        self.roles: dict[str, str] = {k.lower(): v for k, v in (roles or {}).items()}

    def get_user_role(self, email: str) -> str | None:
        return self.roles.get(email.lower())

    def promote_pending_user(self, email: str, now: int | None = None) -> str:
        key = email.lower()
        role = self.roles.get(key)
        if role is None:
            return "not_found"
        if role == "pending":
            self.roles[key] = "user"
            return "promoted"
        if role in ("user", "admin"):
            return "already_active"
        return "not_found"


class FakeTurnstile:
    def __init__(self, allow: bool = True):
        self.allow = allow
        self.calls: list[tuple[str, str | None]] = []

    async def verify(self, token: str, remote_ip: str | None = None) -> bool:
        self.calls.append((token, remote_ip))
        return self.allow


class FakeOIDC:
    def __init__(self, claims: dict | None = None):
        self.claims = claims or {"sub": "user-sub-1", "email": "alice@example.com"}

    async def get_metadata(self):
        return {
            "authorization_endpoint": "https://auth.publicai.co/oauth2/authorize",
            "token_endpoint": "https://auth.publicai.co/oauth2/token",
            "jwks_uri": "https://cognito-idp.eu-central-2.amazonaws.com/pool/.well-known/jwks.json",
            "issuer": "https://cognito-idp.eu-central-2.amazonaws.com/pool",
        }

    async def exchange_code_and_verify(self, code: str, code_verifier: str):
        return self.claims


class TestSettings(unittest.TestCase):
    def test_placeholder_secrets_are_treated_as_missing(self):
        with mock.patch.dict(
            "os.environ",
            {
                "PHONE_HASH_PEPPER": "placeholder-replace-in-console",
                "SESSION_SECRET": "placeholder-replace-in-console",
                "TURNSTILE_SITE_KEY": "placeholder-replace-in-console",
                "TURNSTILE_SECRET_KEY": "placeholder-replace-in-console",
                "SMS_ORIGINATION_IDENTITY": "placeholder-replace-in-console",
                "OAUTH_CLIENT_ID": "cid",
                "OPENID_PROVIDER_URL": "https://issuer/.well-known/openid-configuration",
                "DATABASE_URL": "postgresql://u:p@h/db",
                "DYNAMODB_TABLE": "tbl",
            },
            clear=True,
        ):
            cfg = Settings.from_env()
            self.assertEqual(cfg.phone_hash_pepper, "")
            self.assertEqual(cfg.session_secret, "")
            self.assertEqual(cfg.sms_origination_identity, "")
            self.assertFalse(cfg.turnstile_enabled)
            self.assertEqual(cfg.missing_required_secrets(), ["PHONE_HASH_PEPPER", "SESSION_SECRET"])


@unittest.skipUnless(importlib.util.find_spec("phonenumbers"), "phonenumbers package required")
class TestCryptoAndPhoneHelpers(unittest.TestCase):
    def test_phone_normalization_and_country_filters(self):
        from crypto_utils import PhoneValidationError, normalize_and_validate_phone

        e164, region = normalize_and_validate_phone("+41 79 123 45 67")
        self.assertEqual(e164, "+41791234567")
        self.assertEqual(region, "CH")

        with self.assertRaises(PhoneValidationError):
            normalize_and_validate_phone("0791234567")

        with self.assertRaises(PhoneValidationError):
            normalize_and_validate_phone("+41791234567", allowed_countries=frozenset({"US", "GB"}))

        with self.assertRaises(PhoneValidationError):
            normalize_and_validate_phone("+41791234567", blocked_countries=frozenset({"CH"}))

    def test_cookie_signing_and_expiry(self):
        from crypto_utils import sign_cookie_payload, verify_cookie_payload

        tok = sign_cookie_payload("secret", {"sub": "u1", "email": "a@b.com"}, ttl_seconds=60, now=1000)
        parsed = verify_cookie_payload("secret", tok, now=1030)
        self.assertEqual(parsed["sub"], "u1")
        self.assertIsNone(verify_cookie_payload("wrong-secret", tok, now=1030))
        self.assertIsNone(verify_cookie_payload("secret", tok, now=1061))


@unittest.skipUnless(
    all(importlib.util.find_spec(m) for m in ("fastapi", "httpx", "boto3", "phonenumbers", "jwt")),
    "phone-verify runtime dependencies required",
)
class TestPhoneVerifyEndToEnd(unittest.TestCase):
    def _build(self, roles=None, turnstile_ok=True, **setting_overrides):
        from fastapi.testclient import TestClient

        from app import SESSION_COOKIE, create_app
        from crypto_utils import sign_cookie_payload
        from storage import DynamoVerificationStore

        cfg = _make_settings(**setting_overrides)
        ddb = FakeDynamoClient()
        store = DynamoVerificationStore(cfg, client=ddb)
        sms = FakeSMSClient()
        promoter = FakePromoter(roles if roles is not None else {"alice@example.com": "pending"})
        turnstile = FakeTurnstile(allow=turnstile_ok)
        oidc = FakeOIDC()
        app = create_app(
            settings=cfg,
            store=store,
            sms_client=sms,
            promoter=promoter,
            turnstile=turnstile,
            oidc_client=oidc,
        )
        client = TestClient(app, base_url="https://verify.publicai.co")
        return cfg, ddb, store, sms, promoter, turnstile, client, SESSION_COOKIE, sign_cookie_payload

    def test_full_verification_flow_promotes_pending_user_and_blocks_duplicate_phone(self):
        cfg, ddb, _store, sms, promoter, _ts, client, cookie_name, sign = self._build(
            roles={"alice@example.com": "pending", "bob@example.com": "pending"}
        )

        # Alice logs in via signed session cookie
        alice_cookie = sign(cfg.session_secret, {"sub": "sub-alice", "email": "alice@example.com"}, 600)
        client.cookies.set(cookie_name, alice_cookie)

        r = client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Verify you're a real person", r.text)
        self.assertIn("cf-turnstile", r.text)

        # Send code
        r = client.post(
            "/api/send-code",
            json={"phone": "+41 79 123 45 67", "turnstile_token": "tok-1"},
            headers={"Origin": "https://verify.publicai.co", "CF-Connecting-IP": "203.0.113.10"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(sms.sent), 1)
        sent_phone, sent_code = sms.sent[0]
        self.assertEqual(sent_phone, "+41791234567")
        self.assertEqual(len(sent_code), 6)

        # Plaintext phone number must never appear in DynamoDB items
        for item in ddb.items.values():
            self.assertNotIn("+41791234567", str(item))

        # Wrong PIN decrements attempts
        r_bad = client.post(
            "/api/verify-code",
            json={"code": "000000" if sent_code != "000000" else "999999"},
            headers={"Origin": "https://verify.publicai.co"},
        )
        self.assertEqual(r_bad.status_code, 400)
        self.assertIn("2 attempts remaining", r_bad.json()["detail"])

        # Correct PIN verifies and promotes Alice from pending -> user
        r_ok = client.post(
            "/api/verify-code",
            json={"code": sent_code},
            headers={"Origin": "https://verify.publicai.co"},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["status"], "verified")
        self.assertEqual(promoter.roles["alice@example.com"], "user")

        # Bob cannot reuse the same phone number (rejected BEFORE sending SMS!)
        bob_cookie = sign(cfg.session_secret, {"sub": "sub-bob", "email": "bob@example.com"}, 600)
        client.cookies.set(cookie_name, bob_cookie)
        r_dup = client.post(
            "/api/send-code",
            json={"phone": "+41791234567", "turnstile_token": "tok-2"},
            headers={"Origin": "https://verify.publicai.co", "CF-Connecting-IP": "203.0.113.11"},
        )
        self.assertEqual(r_dup.status_code, 409)
        self.assertEqual(len(sms.sent), 1)

    def test_turnstile_failure_blocks_sms_send(self):
        cfg, _ddb, _store, sms, _promoter, _ts, client, cookie_name, sign = self._build(turnstile_ok=False)
        client.cookies.set(cookie_name, sign(cfg.session_secret, {"sub": "sub-alice", "email": "alice@example.com"}, 600))
        r = client.post(
            "/api/send-code",
            json={"phone": "+41791234567", "turnstile_token": "bad"},
            headers={"Origin": "https://verify.publicai.co"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(sms.sent), 0)

    def test_cross_origin_post_rejected(self):
        cfg, _ddb, _store, sms, _promoter, _ts, client, cookie_name, sign = self._build()
        client.cookies.set(cookie_name, sign(cfg.session_secret, {"sub": "sub-alice", "email": "alice@example.com"}, 600))
        r = client.post(
            "/api/send-code",
            json={"phone": "+41791234567", "turnstile_token": "tok"},
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(len(sms.sent), 0)

    def test_resend_cooldown_enforced(self):
        cfg, _ddb, _store, sms, _promoter, _ts, client, cookie_name, sign = self._build()
        client.cookies.set(cookie_name, sign(cfg.session_secret, {"sub": "sub-alice", "email": "alice@example.com"}, 600))
        r1 = client.post(
            "/api/send-code",
            json={"phone": "+41791234567", "turnstile_token": "tok-1"},
            headers={"Origin": "https://verify.publicai.co"},
        )
        self.assertEqual(r1.status_code, 200)
        r2 = client.post(
            "/api/send-code",
            json={"phone": "+41791234567", "turnstile_token": "tok-2"},
            headers={"Origin": "https://verify.publicai.co"},
        )
        self.assertEqual(r2.status_code, 429)
        self.assertEqual(len(sms.sent), 1)

    def test_end_user_messaging_sms_client_passes_expected_parameters(self):
        from storage import EndUserMessagingSMSClient

        cfg = _make_settings(
            sms_configuration_set="prod-publicai-phone-verify-sms",
            sms_origination_identity="PublicAI",
            sms_max_price_usd="0.15",
            sms_dry_run=True,
        )
        mock_boto = mock.MagicMock()
        mock_boto.send_text_message.return_value = {"MessageId": "msg-abc"}
        sms = EndUserMessagingSMSClient(cfg, client=mock_boto)

        msg_id = sms.send_otp("+41791234567", "654321")
        self.assertEqual(msg_id, "msg-abc")
        mock_boto.send_text_message.assert_called_once()
        kwargs = mock_boto.send_text_message.call_args.kwargs
        self.assertEqual(kwargs["DestinationPhoneNumber"], "+41791234567")
        self.assertEqual(kwargs["MessageType"], "TRANSACTIONAL")
        self.assertEqual(kwargs["ConfigurationSetName"], "prod-publicai-phone-verify-sms")
        self.assertEqual(kwargs["OriginationIdentity"], "PublicAI")
        self.assertEqual(kwargs["MaxPrice"], "0.15")
        self.assertTrue(kwargs["DryRun"])
        self.assertIn("654321", kwargs["MessageBody"])

    def test_openwebui_promoter_updates_only_pending_users(self):
        import types
        from storage import OpenWebUIPromoter

        executed = []

        class FakeCursor:
            def __init__(self, row_seq):
                self._rows = list(row_seq)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                executed.append((sql, params))

            def fetchone(self):
                return self._rows.pop(0) if self._rows else None

        class FakeConn:
            def __init__(self, row_seq):
                self._rows = row_seq
                self.committed = False

            def cursor(self):
                return FakeCursor(self._rows)

            def commit(self):
                self.committed = True

            def close(self):
                pass

        fake_pg = types.ModuleType("psycopg2")
        fake_pg.connect = mock.MagicMock(side_effect=[FakeConn([("uid-1",)]), FakeConn([None, ("admin",)]), FakeConn([None, None])])

        promoter = OpenWebUIPromoter(_make_settings())
        with mock.patch.dict(sys.modules, {"psycopg2": fake_pg}):
            self.assertEqual(promoter.promote_pending_user("new@example.com", now=123456), "promoted")
            self.assertEqual(promoter.promote_pending_user("admin@example.com", now=123456), "already_active")
            self.assertEqual(promoter.promote_pending_user("missing@example.com", now=123456), "not_found")
        self.assertIn('WHERE role = %s AND lower(email) = lower(%s)', executed[0][0])
        self.assertEqual(executed[0][1], ("user", 123456, "pending", "new@example.com"))


if __name__ == "__main__":
    unittest.main()
