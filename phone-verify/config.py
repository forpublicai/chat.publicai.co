"""Runtime configuration for the Public AI phone verification gate."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


PLACEHOLDER_VALUES = frozenset({"", "placeholder-replace-in-console"})


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_csv_upper(name: str) -> frozenset[str]:
    raw = os.getenv(name, "")
    items = {part.strip().upper() for part in raw.split(",") if part.strip()}
    return frozenset(items)


def _clean_secret(name: str) -> str:
    val = os.getenv(name, "").strip()
    return "" if val in PLACEHOLDER_VALUES else val


@dataclass(frozen=True)
class Settings:
    public_base_url: str
    chat_url: str
    openid_provider_url: str
    oauth_client_id: str
    oauth_client_secret: str
    database_url: str
    aws_region: str
    sms_region: str
    dynamodb_table: str
    sms_configuration_set: str
    sms_origination_identity: str
    sms_max_price_usd: str
    sms_dry_run: bool
    turnstile_site_key: str
    turnstile_secret_key: str
    phone_hash_pepper: str
    session_secret: str
    allowed_countries: frozenset[str] = field(default_factory=frozenset)
    blocked_countries: frozenset[str] = field(default_factory=frozenset)
    otp_ttl_seconds: int = 600
    otp_max_attempts: int = 5
    resend_cooldown_seconds: int = 60
    max_sends_per_user_24h: int = 5
    max_sends_per_ip_1h: int = 10
    max_sends_per_phone_24h: int = 5
    session_ttl_seconds: int = 1800
    trust_proxy_headers: bool = True

    @property
    def callback_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/auth/callback"

    @property
    def cookie_secure(self) -> bool:
        return self.public_base_url.startswith("https://")

    @property
    def turnstile_enabled(self) -> bool:
        return bool(self.turnstile_site_key and self.turnstile_secret_key)

    def missing_required_secrets(self) -> list[str]:
        missing: list[str] = []
        if not self.phone_hash_pepper:
            missing.append("PHONE_HASH_PEPPER")
        if not self.session_secret:
            missing.append("SESSION_SECRET")
        if not self.oauth_client_id:
            missing.append("OAUTH_CLIENT_ID")
        if not self.openid_provider_url:
            missing.append("OPENID_PROVIDER_URL")
        if not self.database_url:
            missing.append("DATABASE_URL")
        if not self.dynamodb_table:
            missing.append("DYNAMODB_TABLE")
        return missing

    @classmethod
    def from_env(cls) -> "Settings":
        aws_region = os.getenv("AWS_REGION", "eu-central-2").strip()
        sms_region = os.getenv("SMS_REGION", "").strip() or aws_region
        return cls(
            public_base_url=os.getenv("PUBLIC_BASE_URL", "https://verify.publicai.co").strip().rstrip("/"),
            chat_url=os.getenv("CHAT_URL", "https://chat.publicai.co").strip().rstrip("/"),
            openid_provider_url=os.getenv("OPENID_PROVIDER_URL", "").strip(),
            oauth_client_id=os.getenv("OAUTH_CLIENT_ID", "").strip(),
            oauth_client_secret=os.getenv("OAUTH_CLIENT_SECRET", "").strip(),
            database_url=os.getenv("DATABASE_URL", "").strip(),
            aws_region=aws_region,
            sms_region=sms_region,
            dynamodb_table=os.getenv("DYNAMODB_TABLE", "").strip(),
            sms_configuration_set=os.getenv("SMS_CONFIGURATION_SET", "").strip(),
            sms_origination_identity=_clean_secret("SMS_ORIGINATION_IDENTITY"),
            sms_max_price_usd=os.getenv("SMS_MAX_PRICE_USD", "0.20").strip(),
            sms_dry_run=_env_bool("SMS_DRY_RUN", False),
            turnstile_site_key=_clean_secret("TURNSTILE_SITE_KEY"),
            turnstile_secret_key=_clean_secret("TURNSTILE_SECRET_KEY"),
            phone_hash_pepper=_clean_secret("PHONE_HASH_PEPPER"),
            session_secret=_clean_secret("SESSION_SECRET"),
            allowed_countries=_env_csv_upper("ALLOWED_COUNTRIES"),
            blocked_countries=_env_csv_upper("BLOCKED_COUNTRIES"),
            otp_ttl_seconds=_env_int("OTP_TTL_SECONDS", 600),
            otp_max_attempts=_env_int("OTP_MAX_ATTEMPTS", 5),
            resend_cooldown_seconds=_env_int("RESEND_COOLDOWN_SECONDS", 60),
            max_sends_per_user_24h=_env_int("MAX_SENDS_PER_USER_24H", 5),
            max_sends_per_ip_1h=_env_int("MAX_SENDS_PER_IP_1H", 10),
            max_sends_per_phone_24h=_env_int("MAX_SENDS_PER_PHONE_24H", 5),
            session_ttl_seconds=_env_int("SESSION_TTL_SECONDS", 1800),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", True),
        )
