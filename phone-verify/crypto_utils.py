"""Cryptographic, token-signing, PKCE, and E.164 phone helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

import phonenumbers


class PhoneValidationError(ValueError):
    """Raised when a submitted phone number is invalid or disallowed."""


def hmac_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_phone(pepper: str, e164_phone: str) -> str:
    return hmac_hex(pepper, f"phone:v1:{e164_phone}")


def hash_ip(pepper: str, ip_address: str) -> str:
    return hmac_hex(pepper, f"ip:v1:{ip_address}")[:32]


def hash_otp(pepper: str, user_sub: str, phone_hash: str, code: str) -> str:
    return hmac_hex(pepper, f"otp:v1:{user_sub}:{phone_hash}:{code}")


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def verify_otp_hash(expected_hash: str, pepper: str, user_sub: str, phone_hash: str, code: str) -> bool:
    candidate = hash_otp(pepper, user_sub, phone_hash, code)
    return hmac.compare_digest(expected_hash, candidate)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def sign_cookie_payload(secret: str, payload: dict[str, Any], ttl_seconds: int, now: int | None = None) -> str:
    ts = int(time.time()) if now is None else now
    body = {**payload, "iat": ts, "exp": ts + ttl_seconds}
    encoded = _b64url_encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = _b64url_encode(hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{sig}"


def verify_cookie_payload(secret: str, token: str | None, now: int | None = None) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    encoded, sig = parts
    expected_sig = _b64url_encode(
        hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        payload = json.loads(_b64url_decode(encoded).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    ts = int(time.time()) if now is None else now
    exp = payload.get("exp")
    if not isinstance(exp, int) or ts >= exp:
        return None
    return payload


def generate_pkce_pair() -> tuple[str, str]:
    verifier = _b64url_encode(secrets.token_bytes(32))
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def normalize_and_validate_phone(
    raw_phone: str,
    allowed_countries: frozenset[str] = frozenset(),
    blocked_countries: frozenset[str] = frozenset(),
) -> tuple[str, str]:
    """Validate and normalize a phone number to E.164 and ISO-3166-1 alpha-2 country code."""
    cleaned = (raw_phone or "").strip()
    if not cleaned:
        raise PhoneValidationError("Please enter a phone number in international format (e.g., +41791234567).")
    if not cleaned.startswith("+"):
        raise PhoneValidationError("Please include your country code starting with '+' (e.g., +1, +41, +44).")
    try:
        parsed = phonenumbers.parse(cleaned, None)
    except phonenumbers.NumberParseException as exc:
        raise PhoneValidationError("Invalid phone number format. Include your country code starting with '+'.") from exc

    if not (phonenumbers.is_possible_number(parsed) and phonenumbers.is_valid_number(parsed)):
        raise PhoneValidationError("That phone number does not appear to be valid.")

    region = (phonenumbers.region_code_for_number(parsed) or "").upper()
    if not region:
        raise PhoneValidationError("Unable to determine the country for this phone number.")
    if allowed_countries and region not in allowed_countries:
        raise PhoneValidationError(f"Phone verification is not currently enabled for country code {region}.")
    if blocked_countries and region in blocked_countries:
        raise PhoneValidationError(f"Phone verification is not currently available for country code {region}.")

    e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    return e164, region
