"""AWS DynamoDB, AWS End User Messaging SMS, Open WebUI Postgres, Turnstile, and Cognito OIDC clients."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import boto3
import httpx
import jwt
from botocore.exceptions import ClientError

from config import Settings

logger = logging.getLogger("phone_verify.storage")


class RateLimitError(Exception):
    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = retry_after


class PhoneAlreadyUsedError(Exception):
    """Raised when a phone number hash has already been claimed by another account."""


class UserAlreadyVerifiedError(Exception):
    """Raised when a Cognito user has already completed phone verification."""


class SMSSendError(Exception):
    """Raised when AWS End User Messaging rejects or fails to send an SMS."""


@dataclass(frozen=True)
class OTPChallenge:
    phone_hash: str
    country_code: str
    otp_hash: str
    attempts: int
    expires_at: int


class DynamoVerificationStore:
    """Single-table DynamoDB store for verified phone hashes, OTP challenges, and rate limits."""

    def __init__(self, settings: Settings, client: Any = None):
        self._settings = settings
        self._table = settings.dynamodb_table
        self._client = client or boto3.client("dynamodb", region_name=settings.aws_region)

    def get_user_verification(self, user_sub: str) -> dict[str, Any] | None:
        resp = self._client.get_item(
            TableName=self._table,
            Key={"pk": {"S": f"USER#{user_sub}"}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if not item:
            return None
        return {
            "user_sub": user_sub,
            "phone_hash": item.get("phone_hash", {}).get("S", ""),
            "country_code": item.get("country_code", {}).get("S", ""),
            "verified_at": int(item.get("verified_at", {}).get("N", "0")),
        }

    def is_phone_claimed(self, phone_hash: str) -> bool:
        resp = self._client.get_item(
            TableName=self._table,
            Key={"pk": {"S": f"PHONE#{phone_hash}"}},
            ConsistentRead=True,
        )
        return "Item" in resp

    def _increment_counter(self, pk: str, ttl_epoch: int) -> int:
        resp = self._client.update_item(
            TableName=self._table,
            Key={"pk": {"S": pk}},
            UpdateExpression="ADD #cnt :inc SET #ttl = if_not_exists(#ttl, :ttl)",
            ExpressionAttributeNames={"#cnt": "count", "#ttl": "ttl"},
            ExpressionAttributeValues={
                ":inc": {"N": "1"},
                ":ttl": {"N": str(ttl_epoch)},
            },
            ReturnValues="UPDATED_NEW",
        )
        return int(resp["Attributes"]["count"]["N"])

    def check_and_increment_rate_limits(
        self,
        user_sub: str,
        ip_hash: str,
        phone_hash: str,
        now: int | None = None,
    ) -> None:
        ts = int(time.time()) if now is None else now

        # 1. Per-user resend cooldown
        cooldown_resp = self._client.get_item(
            TableName=self._table,
            Key={"pk": {"S": f"COOLDOWN#{user_sub}"}},
            ConsistentRead=True,
        )
        cooldown_item = cooldown_resp.get("Item")
        if cooldown_item:
            expires_at = int(cooldown_item.get("expires_at", {}).get("N", "0"))
            if expires_at > ts:
                wait = expires_at - ts
                raise RateLimitError(
                    f"Please wait {wait} seconds before requesting another verification code.",
                    retry_after=wait,
                )

        day_bucket = ts // 86400
        hour_bucket = ts // 3600

        # 2. Per-user 24h cap
        user_count = self._increment_counter(
            f"RL_USER#{user_sub}#{day_bucket}",
            ttl_epoch=(day_bucket + 2) * 86400,
        )
        if user_count > self._settings.max_sends_per_user_24h:
            raise RateLimitError(
                "You have reached the daily verification code limit. Please try again tomorrow.",
                retry_after=3600,
            )

        # 3. Per-IP 1h cap
        ip_count = self._increment_counter(
            f"RL_IP#{ip_hash}#{hour_bucket}",
            ttl_epoch=(hour_bucket + 2) * 3600,
        )
        if ip_count > self._settings.max_sends_per_ip_1h:
            raise RateLimitError(
                "Too many verification requests from this network. Please try again later.",
                retry_after=1800,
            )

        # 4. Per-phone 24h cap (protects third parties from SMS bombing)
        phone_count = self._increment_counter(
            f"RL_PHONE#{phone_hash}#{day_bucket}",
            ttl_epoch=(day_bucket + 2) * 86400,
        )
        if phone_count > self._settings.max_sends_per_phone_24h:
            raise RateLimitError(
                "Too many verification codes have been sent to this phone number today. Please try again tomorrow.",
                retry_after=3600,
            )

        # 5. Record resend cooldown
        cooldown_expires = ts + self._settings.resend_cooldown_seconds
        self._client.put_item(
            TableName=self._table,
            Item={
                "pk": {"S": f"COOLDOWN#{user_sub}"},
                "expires_at": {"N": str(cooldown_expires)},
                "ttl": {"N": str(cooldown_expires + 60)},
            },
        )

    def store_otp_challenge(
        self,
        user_sub: str,
        phone_hash: str,
        country_code: str,
        otp_hash: str,
        now: int | None = None,
    ) -> int:
        ts = int(time.time()) if now is None else now
        expires_at = ts + self._settings.otp_ttl_seconds
        self._client.put_item(
            TableName=self._table,
            Item={
                "pk": {"S": f"OTP#{user_sub}"},
                "phone_hash": {"S": phone_hash},
                "country_code": {"S": country_code},
                "otp_hash": {"S": otp_hash},
                "attempts": {"N": "0"},
                "created_at": {"N": str(ts)},
                "expires_at": {"N": str(expires_at)},
                "ttl": {"N": str(expires_at + 300)},
            },
        )
        return expires_at

    def get_otp_challenge(self, user_sub: str, now: int | None = None) -> OTPChallenge | None:
        ts = int(time.time()) if now is None else now
        resp = self._client.get_item(
            TableName=self._table,
            Key={"pk": {"S": f"OTP#{user_sub}"}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if not item:
            return None
        expires_at = int(item.get("expires_at", {}).get("N", "0"))
        if expires_at <= ts:
            return None
        return OTPChallenge(
            phone_hash=item["phone_hash"]["S"],
            country_code=item.get("country_code", {}).get("S", ""),
            otp_hash=item["otp_hash"]["S"],
            attempts=int(item.get("attempts", {}).get("N", "0")),
            expires_at=expires_at,
        )

    def record_failed_attempt(self, user_sub: str) -> int:
        resp = self._client.update_item(
            TableName=self._table,
            Key={"pk": {"S": f"OTP#{user_sub}"}},
            UpdateExpression="ADD attempts :inc",
            ExpressionAttributeValues={":inc": {"N": "1"}},
            ReturnValues="UPDATED_NEW",
        )
        attempts = int(resp["Attributes"]["attempts"]["N"])
        if attempts >= self._settings.otp_max_attempts:
            self._client.delete_item(
                TableName=self._table,
                Key={"pk": {"S": f"OTP#{user_sub}"}},
            )
        return attempts

    def claim_phone_and_verify_user(
        self,
        user_sub: str,
        phone_hash: str,
        country_code: str,
        now: int | None = None,
    ) -> None:
        ts = int(time.time()) if now is None else now
        try:
            self._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                "pk": {"S": f"PHONE#{phone_hash}"},
                                "user_sub": {"S": user_sub},
                                "country_code": {"S": country_code},
                                "verified_at": {"N": str(ts)},
                            },
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                "pk": {"S": f"USER#{user_sub}"},
                                "phone_hash": {"S": phone_hash},
                                "country_code": {"S": country_code},
                                "verified_at": {"N": str(ts)},
                            },
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                    {
                        "Delete": {
                            "TableName": self._table,
                            "Key": {"pk": {"S": f"OTP#{user_sub}"}},
                        }
                    },
                ]
            )
        except ClientError as exc:
            err = exc.response.get("Error", {})
            if err.get("Code") == "TransactionCanceledException":
                reasons = exc.response.get("CancellationReasons", [])
                if len(reasons) > 0 and reasons[0].get("Code") == "ConditionalCheckFailed":
                    raise PhoneAlreadyUsedError("This phone number is already associated with another account.") from exc
                if len(reasons) > 1 and reasons[1].get("Code") == "ConditionalCheckFailed":
                    raise UserAlreadyVerifiedError("This account is already verified.") from exc
            raise


class EndUserMessagingSMSClient:
    """Sends transactional OTP SMS messages via AWS End User Messaging (pinpoint-sms-voice-v2)."""

    def __init__(self, settings: Settings, client: Any = None):
        self._settings = settings
        self._client = client or boto3.client("pinpoint-sms-voice-v2", region_name=settings.sms_region)

    def send_otp(self, e164_phone: str, code: str) -> str:
        ttl_minutes = max(1, self._settings.otp_ttl_seconds // 60)
        body = (
            f"Your Public AI verification code is {code}. "
            f"It expires in {ttl_minutes} minutes. Do not share this code."
        )
        kwargs: dict[str, Any] = {
            "DestinationPhoneNumber": e164_phone,
            "MessageBody": body,
            "MessageType": "TRANSACTIONAL",
            "DryRun": self._settings.sms_dry_run,
        }
        if self._settings.sms_configuration_set:
            kwargs["ConfigurationSetName"] = self._settings.sms_configuration_set
        if self._settings.sms_origination_identity:
            kwargs["OriginationIdentity"] = self._settings.sms_origination_identity
        if self._settings.sms_max_price_usd:
            kwargs["MaxPrice"] = self._settings.sms_max_price_usd

        try:
            resp = self._client.send_text_message(**kwargs)
        except ClientError as exc:
            code_name = exc.response.get("Error", {}).get("Code", "UnknownError")
            logger.error("AWS End User Messaging SendTextMessage failed: %s", code_name)
            raise SMSSendError(f"Unable to deliver SMS right now ({code_name}).") from exc

        return resp.get("MessageId", "dry-run" if self._settings.sms_dry_run else "")


class OpenWebUIPromoter:
    """Promotes phone-verified Open WebUI users from 'pending' to 'user' in Postgres."""

    def __init__(self, settings: Settings):
        self._database_url = settings.database_url

    def _connect(self):
        import psycopg2

        return psycopg2.connect(self._database_url, connect_timeout=5)

    def get_user_role(self, email: str) -> str | None:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT role FROM "user" WHERE lower(email) = lower(%s) LIMIT 1',
                    (email,),
                )
                row = cur.fetchone()
                return row[0] if row else None
        finally:
            conn.close()

    def promote_pending_user(self, email: str, now: int | None = None) -> str:
        """Promote a pending user to 'user'. Returns 'promoted', 'already_active', or 'not_found'."""
        ts = int(time.time()) if now is None else now
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'UPDATE "user" SET role = %s, updated_at = %s '
                    'WHERE role = %s AND lower(email) = lower(%s) RETURNING id',
                    ("user", ts, "pending", email),
                )
                if cur.fetchone() is not None:
                    conn.commit()
                    return "promoted"

                cur.execute(
                    'SELECT role FROM "user" WHERE lower(email) = lower(%s) LIMIT 1',
                    (email,),
                )
                row = cur.fetchone()
                conn.commit()
                if row is None:
                    return "not_found"
                if row[0] in ("user", "admin"):
                    return "already_active"
                return "not_found"
        finally:
            conn.close()


class TurnstileVerifier:
    """Server-side verifier for Cloudflare Turnstile tokens."""

    SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

    def __init__(self, settings: Settings):
        self._secret_key = settings.turnstile_secret_key
        self._enabled = settings.turnstile_enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def verify(self, token: str, remote_ip: str | None = None) -> bool:
        if not self._enabled:
            return True
        if not token or not token.strip():
            return False
        payload: dict[str, str] = {"secret": self._secret_key, "response": token.strip()}
        if remote_ip:
            payload["remoteip"] = remote_ip
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(self.SITEVERIFY_URL, data=payload)
                resp.raise_for_status()
                data = resp.json()
                return bool(data.get("success"))
        except Exception as exc:
            logger.error("Cloudflare Turnstile verification failed: %s", type(exc).__name__)
            return False


class CognitoOIDCClient:
    """OIDC Authorization Code + PKCE client for AWS Cognito."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._metadata: dict[str, Any] | None = None
        self._jwks_client: jwt.PyJWKClient | None = None

    async def get_metadata(self) -> dict[str, Any]:
        if self._metadata is not None:
            return self._metadata
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(self._settings.openid_provider_url)
            resp.raise_for_status()
            self._metadata = resp.json()
        return self._metadata

    async def exchange_code_and_verify(self, code: str, code_verifier: str) -> dict[str, Any]:
        meta = await self.get_metadata()
        token_url = meta["token_endpoint"]
        data: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": self._settings.oauth_client_id,
            "code": code,
            "redirect_uri": self._settings.callback_url,
            "code_verifier": code_verifier,
        }
        auth = (
            (self._settings.oauth_client_id, self._settings.oauth_client_secret)
            if self._settings.oauth_client_secret
            else None
        )
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(token_url, data=data, auth=auth)
            resp.raise_for_status()
            tokens = resp.json()

        id_token = tokens.get("id_token")
        if not id_token:
            raise ValueError("Cognito token response did not include an id_token.")

        if self._jwks_client is None:
            self._jwks_client = jwt.PyJWKClient(meta["jwks_uri"])

        signing_key = self._jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self._settings.oauth_client_id,
            issuer=meta["issuer"],
        )
        if not claims.get("sub") or not claims.get("email"):
            raise ValueError("Cognito ID token missing required sub or email claims.")
        return claims
