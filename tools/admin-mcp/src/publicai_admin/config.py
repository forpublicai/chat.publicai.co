"""Configuration loading for Public AI super-admin tooling.

Defaults are intentionally hardcoded to Public AI's production Zuplo project
(`maroon_confused_gopher` / `dev-portal-with-api-keys`) and production Lago API
(`https://lago-api.publicai.co`), and only switch to staging when explicitly
overridden via `PUBLICAI_ADMIN_ENV=staging` (or CLI `--staging`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

EnvironmentName = Literal["production", "staging"]

# Hardcoded Public AI Zuplo coordinates
ZUPLO_ACCOUNT_NAME = "maroon_confused_gopher"
ZUPLO_PROJECT_NAME = "dev-portal-with-api-keys"
ZUPLO_API_BASE = "https://dev.zuplo.com/v1"

# Hardcoded Public AI Lago endpoints (from argo/environments/{prod,staging}/platform-values.yaml)
LAGO_PROD_API_URL = "https://lago-api.publicai.co"
LAGO_STAGING_API_URL = "https://lago-api.ai-staging.chat"

DEFAULT_MAX_GIFT_USD = 500.0
DEFAULT_WALLET_NAME = "Prepaid Credits"


class ConfigurationError(ValueError):
    """Raised when required admin credentials or environment settings are invalid."""


def _find_default_dotenv() -> Path | None:
    """Locate `tools/admin-mcp/.env` relative to this package if present."""
    # src/publicai_admin/config.py -> parents[2] is tools/admin-mcp/
    candidate = Path(__file__).resolve().parents[2] / ".env"
    if candidate.is_file():
        return candidate
    cwd_candidate = Path.cwd() / ".env"
    if cwd_candidate.is_file():
        return cwd_candidate
    return None


def _normalize_env(raw: str | None) -> EnvironmentName:
    value = (raw or "production").strip().lower()
    if value in ("prod", "production"):
        return "production"
    if value in ("stage", "staging"):
        return "staging"
    raise ConfigurationError(
        f"Invalid PUBLICAI_ADMIN_ENV={raw!r}. Expected 'production' or 'staging'."
    )


@dataclass(frozen=True)
class AdminConfig:
    """Resolved runtime configuration (never serialize API keys in logs/output)."""

    environment: EnvironmentName
    lago_api_url: str
    lago_api_key: str
    zuplo_api_base: str
    zuplo_account_name: str
    zuplo_project_name: str
    zuplo_api_key: str
    zuplo_bucket_override: str | None
    max_gift_usd: float
    wallet_name: str
    dotenv_path: str | None = None

    @classmethod
    def from_env(
        cls,
        *,
        env_override: str | None = None,
        dotenv_path: Path | None = None,
        load_dotenv_file: bool = True,
    ) -> "AdminConfig":
        """Load configuration from environment variables (and optional `.env`).

        Process environment variables always take precedence over `.env` values.
        """
        loaded_from: str | None = None
        if load_dotenv_file:
            target = dotenv_path or _find_default_dotenv()
            if target is not None and target.is_file():
                load_dotenv(target, override=False)
                loaded_from = str(target)

        environment = _normalize_env(env_override or os.getenv("PUBLICAI_ADMIN_ENV"))

        if environment == "staging":
            lago_api_url = (
                os.getenv("LAGO_STAGING_API_URL")
                or os.getenv("LAGO_API_URL")
                or LAGO_STAGING_API_URL
            ).rstrip("/")
            lago_api_key = (
                os.getenv("LAGO_STAGING_API_KEY")
                or os.getenv("LAGO_API_KEY")
                or ""
            ).strip()
            zuplo_bucket_override = (
                os.getenv("ZUPLO_STAGING_BUCKET_NAME")
                or os.getenv("ZUPLO_BUCKET_NAME")
                or os.getenv("ZP_API_KEY_SERVICE_BUCKET_NAME")
                or None
            )
        else:
            lago_api_url = (
                os.getenv("LAGO_API_URL") or LAGO_PROD_API_URL
            ).rstrip("/")
            lago_api_key = (os.getenv("LAGO_API_KEY") or "").strip()
            zuplo_bucket_override = (
                os.getenv("ZUPLO_BUCKET_NAME")
                or os.getenv("ZP_API_KEY_SERVICE_BUCKET_NAME")
                or None
            )

        if zuplo_bucket_override is not None:
            zuplo_bucket_override = zuplo_bucket_override.strip() or None

        zuplo_api_key = (
            os.getenv("ZUPLO_API_KEY")
            or os.getenv("ZP_DEVELOPER_API_KEY")
            or ""
        ).strip()

        raw_max_gift = os.getenv("PUBLICAI_MAX_GIFT_USD", str(DEFAULT_MAX_GIFT_USD))
        try:
            max_gift_usd = float(raw_max_gift)
        except ValueError as exc:
            raise ConfigurationError(
                f"Invalid PUBLICAI_MAX_GIFT_USD={raw_max_gift!r}: must be a positive number."
            ) from exc
        if max_gift_usd <= 0:
            raise ConfigurationError("PUBLICAI_MAX_GIFT_USD must be greater than 0.")

        wallet_name = (os.getenv("LAGO_WALLET_NAME") or DEFAULT_WALLET_NAME).strip()

        return cls(
            environment=environment,
            lago_api_url=lago_api_url,
            lago_api_key=lago_api_key,
            zuplo_api_base=ZUPLO_API_BASE,
            zuplo_account_name=ZUPLO_ACCOUNT_NAME,
            zuplo_project_name=ZUPLO_PROJECT_NAME,
            zuplo_api_key=zuplo_api_key,
            zuplo_bucket_override=zuplo_bucket_override,
            max_gift_usd=max_gift_usd,
            wallet_name=wallet_name,
            dotenv_path=loaded_from,
        )

    def require_lago_credentials(self) -> None:
        if not self.lago_api_key:
            key_hint = (
                "LAGO_STAGING_API_KEY or LAGO_API_KEY"
                if self.environment == "staging"
                else "LAGO_API_KEY"
            )
            raise ConfigurationError(
                f"Missing Lago API key ({key_hint}). "
                "Copy tools/admin-mcp/.env.example to tools/admin-mcp/.env or export it in your shell."
            )

    def require_zuplo_credentials(self) -> None:
        if not self.zuplo_api_key:
            raise ConfigurationError(
                "Missing Zuplo API key (ZUPLO_API_KEY or ZP_DEVELOPER_API_KEY). "
                "Copy tools/admin-mcp/.env.example to tools/admin-mcp/.env or export it in your shell."
            )

    def safe_status(self) -> dict[str, object]:
        """Return non-sensitive diagnostic info safe to print or return to an LLM."""
        return {
            "environment": self.environment,
            "lago_api_url": self.lago_api_url,
            "lago_api_key_configured": bool(self.lago_api_key),
            "zuplo_account_name": self.zuplo_account_name,
            "zuplo_project_name": self.zuplo_project_name,
            "zuplo_api_key_configured": bool(self.zuplo_api_key),
            "zuplo_bucket_override": self.zuplo_bucket_override,
            "max_gift_usd": self.max_gift_usd,
            "preferred_wallet_name": self.wallet_name,
            "dotenv_loaded": self.dotenv_path,
        }
