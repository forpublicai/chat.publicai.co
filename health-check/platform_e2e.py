#!/usr/bin/env python3
"""End-to-end live production synthetic canary for https://platform.publicai.co.

Exercises the complete new-developer onboarding & inference journey:
  1. docs_load           - Visit https://platform.publicai.co/docs
  2. auth0_signup        - Register publicaitests+<rand>@agentmail.to via Auth0
  3. email_verify        - Poll AgentMail inbox & open verification link
  4. auth0_signin        - Sign in to https://platform.publicai.co in a clean browser session
  5. create_api_key      - Create an API key on /settings/api-keys & capture zpka_... key
  6. wallet_balance_2usd - Visit /account/billing & verify $2.00 USD free starter credit
  7. api_list_models     - Call GET https://api.publicai.co/v1/models with the new API key
  8. api_chat_completion - Call POST https://api.publicai.co/v1/chat/completions with the new key
  9. account_cleanup     - Delete the synthetic account from Lago, Zuplo (and Auth0/Stripe if configured)
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import secrets
import string
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlparse

import httpx

E2E_STEPS: tuple[str, ...] = (
    "docs_load",
    "auth0_signup",
    "email_verify",
    "auth0_signin",
    "create_api_key",
    "wallet_balance_2usd",
    "api_list_models",
    "api_chat_completion",
    "account_cleanup",
)

CORE_JOURNEY_STEPS: tuple[str, ...] = E2E_STEPS[:-1]

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ZPKA_RE = re.compile(r"\bzpka_[A-Za-z0-9_-]{12,}\b")
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_WALLET_PRIMARY_USD_RE = re.compile(r"\$(-?\d+(?:\.\d{1,2})?)\s*USD\b", re.IGNORECASE)
_WALLET_REMAINING_RE = re.compile(r"Remaining\s+balance:\s*\$(-?\d+(?:\.\d{1,2})?)", re.IGNORECASE)
_NON_CHAT_TOKENS = ("embed", "rerank", "whisper", "tts", "moderation", "image", "audio")
_NON_STREAM_FALLBACK_STATUS_CODES: frozenset[int] = frozenset({400, 422, 501})


def load_env(env_path: str, verbose: bool = False) -> None:
    """Load environment variables from a .env file without overriding existing process env."""
    if not os.path.exists(env_path):
        if verbose:
            print(f"Note: .env file not found at {env_path}", file=sys.stderr)
        return
    with open(env_path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def sanitize_error_message(
    raw: Any,
    *,
    extra_secrets: list[str] | None = None,
    max_len: int = 320,
) -> str:
    """Redact credentials, tokens, tickets, and passwords from error strings."""
    if raw is None:
        return ""
    text = re.sub(r"\s+", " ", str(raw)).strip()
    if not text:
        return ""

    for secret in extra_secrets or []:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")

    # Redact Bearer / Basic headers and JWTs
    text = re.sub(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[REDACTED_JWT]", text)

    # Redact common API key prefixes (Zuplo, OpenAI/LiteLLM, AgentMail, Stripe, HF, AWS)
    text = re.sub(
        r"\b(zpka|sk|rk|am|hf|ghp|gho|AKIA|ASIA)[-_A-Za-z0-9]{8,}\b",
        "[REDACTED_KEY]",
        text,
    )

    # Redact sensitive query params such as Auth0 verification tickets or OAuth codes
    text = re.sub(
        r"([?&](?:ticket|code|token|access_token|api_key|state)=)[^&\s\"']+",
        r"\1[REDACTED]",
        text,
        flags=re.IGNORECASE,
    )

    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def generate_random_tag(length: int = 12) -> str:
    """Generate a lowercase alphanumeric random tag (e.g. '68z7a45d63r7')."""
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def build_synthetic_email(inbox_email: str, tag: str | None = None) -> tuple[str, str]:
    """Construct `local+<tag>@domain` from base inbox `local@domain`."""
    cleaned = (inbox_email or "").strip()
    if "@" not in cleaned:
        raise ValueError(f"Invalid PLATFORM_E2E_EMAIL_INBOX={inbox_email!r}; expected 'local@domain'.")
    local, domain = cleaned.split("@", 1)
    # Strip any accidental existing +suffix from base inbox config
    base_local = local.split("+", 1)[0].strip()
    if not base_local or not domain.strip():
        raise ValueError(f"Invalid PLATFORM_E2E_EMAIL_INBOX={inbox_email!r}.")
    chosen_tag = tag or generate_random_tag(12)
    if not re.fullmatch(r"[a-z0-9]{6,32}", chosen_tag):
        raise ValueError(f"Invalid synthetic tag {chosen_tag!r}; must be 6-32 lowercase alphanumeric chars.")
    return f"{base_local}+{chosen_tag}@{domain.strip()}", chosen_tag


def is_safe_synthetic_email(candidate_email: str, inbox_email: str) -> bool:
    """Strict safety guard ensuring cleanup ONLY ever deletes `+` synthetic test accounts."""
    if not candidate_email or "@" not in inbox_email:
        return False
    local, domain = inbox_email.strip().split("@", 1)
    base_local = re.escape(local.split("+", 1)[0].strip().lower())
    dom_escaped = re.escape(domain.strip().lower())
    pattern = rf"^{base_local}\+[a-z0-9]{{6,32}}@{dom_escaped}$"
    return bool(re.fullmatch(pattern, candidate_email.strip().lower()))


def generate_test_password() -> str:
    """Generate a strong disposable password satisfying Auth0 complexity rules."""
    rand_hex = secrets.token_hex(8)
    return f"PubAiE2e!{rand_hex}9Z&"


def parse_iso_datetime(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def extract_verification_url(
    text_body: str | None,
    html_body: str | None,
    *,
    auth0_domain: str = "login.publicai.co",
) -> str | None:
    """Extract a verified HTTPS Auth0 email verification URL strictly on `auth0_domain`."""
    candidates: list[str] = []
    for raw_source in (html_body or "", text_body or ""):
        if not raw_source:
            continue
        unescaped = html.unescape(raw_source)
        for match in _URL_RE.findall(unescaped):
            cleaned = match.rstrip(".,;\"'>)]")
            if cleaned not in candidates:
                candidates.append(cleaned)

    expected_host = auth0_domain.lower().strip()

    # Strictly require HTTPS + exact Auth0 hostname match (never follow arbitrary third-party URLs)
    for url in candidates:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host != expected_host:
            continue
        path_and_query = f"{parsed.path}?{parsed.query}".lower()
        if "email-verification" in path_and_query or "ticket=" in path_and_query or "/verify" in path_and_query:
            return url

    return None


def extract_api_key_artifacts(payload: Any) -> tuple[str | None, str | None, str | None]:
    """Recursively inspect a Zuplo/Zudoku JSON payload for (zpka_key, consumer_uuid, auth0_sub)."""
    found_key: str | None = None
    found_uuid: str | None = None
    found_sub: str | None = None

    def _walk(node: Any) -> None:
        nonlocal found_key, found_uuid, found_sub
        if isinstance(node, dict):
            name_val = node.get("name")
            if found_uuid is None and isinstance(name_val, str) and _UUID_RE.match(name_val.strip()):
                # Verify it looks like a consumer object (has tags, managers, metadata, or apiKeys)
                if any(k in node for k in ("tags", "managers", "metadata", "apiKeys", "id")):
                    found_uuid = name_val.strip()

            tags = node.get("tags")
            if isinstance(tags, dict):
                sub_val = tags.get("sub")
                if found_sub is None and isinstance(sub_val, str) and sub_val.strip():
                    found_sub = sub_val.strip()

            key_val = node.get("key")
            if found_key is None and isinstance(key_val, str) and _ZPKA_RE.search(key_val):
                found_key = _ZPKA_RE.search(key_val).group(0)  # type: ignore[union-attr]

            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str) and found_key is None:
            m = _ZPKA_RE.search(node)
            if m:
                found_key = m.group(0)

    _walk(payload)
    return found_key, found_uuid, found_sub


def _is_chat_capable_model(model_id: str) -> bool:
    low = model_id.lower()
    return not any(tok in low for tok in _NON_CHAT_TOKENS)


def select_chat_models(model_ids: list[str], preferred_model: str) -> list[str]:
    """Return ordered eligible chat-capable model IDs to attempt.

    Places ``preferred_model`` first when it is present in ``model_ids``, followed
    by all remaining listed chat-capable models in their original list order.
    Falls back to all listed models in order only if none appear chat-capable.
    """
    deduped: list[str] = []
    seen: set[str] = set()
    for raw_id in model_ids:
        mid = str(raw_id or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            deduped.append(mid)

    if not deduped:
        raise ValueError("Cannot select chat model from empty model list.")

    pref = (preferred_model or "").strip()
    ordered: list[str] = []
    if pref and pref in seen:
        ordered.append(pref)

    for mid in deduped:
        if mid == pref:
            continue
        if _is_chat_capable_model(mid):
            ordered.append(mid)

    if not ordered:
        return deduped
    return ordered


def select_chat_model(model_ids: list[str], preferred_model: str) -> str:
    """Pick preferred_model if listed, otherwise first chat-capable model ID."""
    return select_chat_models(model_ids, preferred_model)[0]


def extract_wallet_ui_balance_usd(main_text: str) -> float | None:
    """Extract the primary displayed Wallet Balance from /account/billing <main> text.

    Matches the primary ``$X.XX USD`` display (or ``Remaining balance: $X.XX`` fallback)
    and deliberately avoids matching unrelated amounts such as ``Total credits: $2.00``
    while the displayed Wallet Balance is still ``$0.00 USD``.
    """
    if not main_text or "loading your balance" in main_text.lower():
        return None
    for pattern in (_WALLET_PRIMARY_USD_RE, _WALLET_REMAINING_RE):
        match = pattern.search(main_text)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def extract_wallet_api_balance_usd(snapshot: dict[str, Any]) -> tuple[float | None, str]:
    """Extract (balance_usd, diagnostic_detail) from a /v1/developer/wallet JSON response."""
    wallets = snapshot.get("wallets") or []
    if not wallets or not isinstance(wallets[0], dict):
        return None, "/v1/developer/wallet returned empty wallets array."
    wallet = wallets[0]
    ongoing = wallet.get("credits_ongoing_balance")
    total = wallet.get("credits_balance")
    raw_bal = ongoing if ongoing not in (None, "") else total
    if raw_bal in (None, ""):
        return None, "/v1/developer/wallet missing credits_ongoing_balance and credits_balance."
    try:
        actual_bal = float(raw_bal)
    except (TypeError, ValueError):
        return (
            None,
            f"/v1/developer/wallet non-numeric balance "
            f"(credits_ongoing_balance={ongoing!r}, credits_balance={total!r})",
        )
    return actual_bal, f"credits_ongoing_balance={ongoing!r}, credits_balance={total!r}"


async def wait_for_wallet_balance(
    page: Any,
    wallet_api_snapshots: list[dict[str, Any]],
    *,
    expected_balance_usd: float,
    timeout_seconds: float = 45.0,
    poll_interval_ms: int = 500,
    reload_backoff_seconds: float = 3.0,
    min_reload_remaining_seconds: float = 2.0,
    dlog: Any = None,
) -> tuple[float, float | None, int]:
    """Wait for BOTH the /account/billing UI balance and /v1/developer/wallet API balance
    to equal ``expected_balance_usd`` within ``timeout_seconds``.

    If a newly provisioned wallet initially settles at a mismatched balance (e.g. ``$0.00``
    while Lago's ``credits_ongoing_balance`` finishes syncing after starter-credit creation),
    reloads ``/account/billing`` with ``reload_backoff_seconds`` spacing until both UI and
    API match or ``timeout_seconds`` elapses.
    """
    deadline = time.monotonic() + timeout_seconds
    reloads = 0
    mismatch_seen_at: float | None = None
    last_main_text = ""
    last_ui_bal: float | None = None
    last_api_bal: float | None = None
    last_api_detail = "no /v1/developer/wallet response captured"

    while time.monotonic() < deadline:
        last_main_text = await page.inner_text("main")
        still_loading = "loading your balance" in last_main_text.lower()
        last_ui_bal = None if still_loading else extract_wallet_ui_balance_usd(last_main_text)

        if wallet_api_snapshots:
            last_api_bal, last_api_detail = extract_wallet_api_balance_usd(wallet_api_snapshots[-1])
        else:
            last_api_bal, last_api_detail = None, "no /v1/developer/wallet response captured"

        ui_ok = last_ui_bal is not None and abs(last_ui_bal - expected_balance_usd) <= 0.01
        api_ok = (not wallet_api_snapshots) or (
            last_api_bal is not None and abs(last_api_bal - expected_balance_usd) <= 0.01
        )

        if ui_ok and api_ok:
            if not wallet_api_snapshots:
                # Give Playwright's async response handler a brief beat to capture the wallet JSON
                await page.wait_for_timeout(min(200, poll_interval_ms))
                if wallet_api_snapshots:
                    last_api_bal, last_api_detail = extract_wallet_api_balance_usd(wallet_api_snapshots[-1])
                    if last_api_bal is None or abs(last_api_bal - expected_balance_usd) > 0.01:
                        api_ok = False
            if ui_ok and api_ok:
                assert last_ui_bal is not None
                return last_ui_bal, last_api_bal, reloads

        now = time.monotonic()
        settled_mismatch = not still_loading and (last_ui_bal is not None or bool(wallet_api_snapshots))
        if settled_mismatch:
            if mismatch_seen_at is None:
                mismatch_seen_at = now
            elif (
                now - mismatch_seen_at >= reload_backoff_seconds
                and deadline - now > min_reload_remaining_seconds
            ):
                reloads += 1
                if dlog:
                    dlog(
                        f"wallet_balance_2usd transient mismatch "
                        f"(ui={last_ui_bal}, {last_api_detail}); reloading /account/billing (attempt {reloads})"
                    )
                wallet_api_snapshots.clear()
                reload_timeout_ms = max(2000, min(30000, int((deadline - now) * 1000)))
                await page.reload(wait_until="domcontentloaded", timeout=reload_timeout_ms)
                mismatch_seen_at = None
                continue
        else:
            mismatch_seen_at = None

        await page.wait_for_timeout(poll_interval_ms)

    ui_str = f"${last_ui_bal:.2f}" if last_ui_bal is not None else "none"
    if wallet_api_snapshots and last_api_bal is None:
        raise RuntimeError(f"{last_api_detail} (ui_balance={ui_str}; reloads={reloads})")
    if last_api_bal is not None and abs(last_api_bal - expected_balance_usd) > 0.01:
        raise RuntimeError(
            f"Wallet API credits_ongoing_balance={last_api_bal:.2f} USD != expected "
            f"{expected_balance_usd:.2f} USD ({last_api_detail}; ui_balance={ui_str}; reloads={reloads})"
        )
    found_amounts = re.findall(r"\$\d+\.\d{2}", last_main_text)
    raise RuntimeError(
        f"Expected wallet UI balance ${expected_balance_usd:.2f} USD on /account/billing; "
        f"saw ui_balance={ui_str}, amounts={found_amounts[:4]} ({last_api_detail}; reloads={reloads})"
    )


@dataclass
class E2EConfig:
    base_url: str = "https://platform.publicai.co"
    api_url: str = "https://api.publicai.co"
    inbox_email: str = "publicaitests@agentmail.to"
    agentmail_api_key: str = ""
    agentmail_api_base: str = "https://api.agentmail.to/v0"
    expected_balance_usd: float = 2.0
    preferred_model: str = "swiss-ai/apertus-v1.5-8b"
    chat_model_timeout_seconds: float = 30.0
    chat_step_timeout_seconds: float = 300.0
    pipeline_timeout_seconds: float | None = None
    email_poll_timeout_seconds: float = 90.0
    email_poll_interval_seconds: float = 3.0
    lago_api_url: str = "https://lago-api.publicai.co"
    lago_api_key: str = ""
    origin_secret: str = ""
    zuplo_api_base: str = "https://dev.zuplo.com/v1"
    zuplo_account_name: str = "maroon_confused_gopher"
    zuplo_project_name: str = "dev-portal-with-api-keys"
    zuplo_bucket_name: str | None = None
    zuplo_api_key: str = ""
    auth0_domain: str = "login.publicai.co"
    auth0_mgmt_domain: str = ""
    auth0_mgmt_client_id: str = ""
    auth0_mgmt_client_secret: str = ""
    stripe_api_key: str = ""
    orphan_sweep_hours: float = 2.0
    headed: bool = False
    keep_account: bool = False
    debug: bool = False
    chromium_executable_path: str | None = None

    @property
    def effective_auth0_mgmt_domain(self) -> str:
        raw = self.auth0_mgmt_domain or self.auth0_domain
        return raw.strip().replace("https://", "").replace("http://", "").rstrip("/")

    @classmethod
    def from_env(
        cls,
        *,
        headed: bool = False,
        keep_account: bool = False,
        debug: bool = False,
        model_override: str | None = None,
    ) -> "E2EConfig":
        bucket = (
            os.environ.get("ZUPLO_BUCKET_NAME")
            or os.environ.get("ZP_API_KEY_SERVICE_BUCKET_NAME")
            or ""
        ).strip() or None
        zuplo_key = (
            os.environ.get("ZUPLO_API_KEY")
            or os.environ.get("ZP_DEVELOPER_API_KEY")
            or ""
        ).strip()
        raw_pipeline_timeout = (os.environ.get("PLATFORM_E2E_TIMEOUT_SECONDS") or "").strip()
        pipeline_timeout = float(raw_pipeline_timeout) if raw_pipeline_timeout else None
        return cls(
            base_url=(os.environ.get("PLATFORM_E2E_BASE_URL") or "https://platform.publicai.co").rstrip("/"),
            api_url=(os.environ.get("PLATFORM_E2E_API_URL") or "https://api.publicai.co").rstrip("/"),
            inbox_email=(os.environ.get("PLATFORM_E2E_EMAIL_INBOX") or "publicaitests@agentmail.to").strip(),
            agentmail_api_key=(os.environ.get("AGENTMAIL_API_KEY") or "").strip(),
            agentmail_api_base=(os.environ.get("AGENTMAIL_API_BASE") or "https://api.agentmail.to/v0").rstrip("/"),
            expected_balance_usd=float(os.environ.get("PLATFORM_E2E_EXPECTED_BALANCE_USD") or "2.0"),
            preferred_model=(
                model_override
                or os.environ.get("PLATFORM_E2E_TEST_MODEL")
                or "swiss-ai/apertus-v1.5-8b"
            ).strip(),
            chat_model_timeout_seconds=float(
                os.environ.get("PLATFORM_E2E_CHAT_MODEL_TIMEOUT_SECONDS") or "30"
            ),
            chat_step_timeout_seconds=float(
                os.environ.get("PLATFORM_E2E_CHAT_STEP_TIMEOUT_SECONDS") or "300"
            ),
            pipeline_timeout_seconds=pipeline_timeout,
            email_poll_timeout_seconds=float(os.environ.get("PLATFORM_E2E_EMAIL_TIMEOUT_SECONDS") or "90"),
            email_poll_interval_seconds=float(os.environ.get("PLATFORM_E2E_EMAIL_POLL_SECONDS") or "3"),
            lago_api_url=(os.environ.get("LAGO_API_URL") or "https://lago-api.publicai.co").rstrip("/"),
            lago_api_key=(os.environ.get("LAGO_API_KEY") or "").strip(),
            origin_secret=(os.environ.get("PUBLICAI_ORIGIN_SECRET") or "").strip(),
            zuplo_api_base=(os.environ.get("ZUPLO_API_BASE") or "https://dev.zuplo.com/v1").rstrip("/"),
            zuplo_account_name=(os.environ.get("ZUPLO_ACCOUNT_NAME") or "maroon_confused_gopher").strip(),
            zuplo_project_name=(os.environ.get("ZUPLO_PROJECT_NAME") or "dev-portal-with-api-keys").strip(),
            zuplo_bucket_name=bucket,
            zuplo_api_key=zuplo_key,
            auth0_domain=(
                (os.environ.get("AUTH0_DOMAIN") or "login.publicai.co")
                .strip()
                .replace("https://", "")
                .replace("http://", "")
                .rstrip("/")
            ),
            auth0_mgmt_domain=(
                (os.environ.get("AUTH0_MGMT_DOMAIN") or "")
                .strip()
                .replace("https://", "")
                .replace("http://", "")
                .rstrip("/")
            ),
            auth0_mgmt_client_id=(os.environ.get("AUTH0_MGMT_CLIENT_ID") or "").strip(),
            auth0_mgmt_client_secret=(os.environ.get("AUTH0_MGMT_CLIENT_SECRET") or "").strip(),
            stripe_api_key=(os.environ.get("STRIPE_API_KEY") or "").strip(),
            orphan_sweep_hours=float(os.environ.get("PLATFORM_E2E_ORPHAN_SWEEP_HOURS") or "2.0"),
            headed=headed,
            keep_account=keep_account,
            debug=debug,
            chromium_executable_path=(os.environ.get("CHROMIUM_EXECUTABLE_PATH") or "").strip() or None,
        )


@dataclass
class RunArtifacts:
    test_email: str = ""
    random_tag: str = ""
    password: str = ""
    signup_started: bool = False
    agentmail_message_ids: list[str] = field(default_factory=list)
    api_key: str | None = None
    consumer_uuid: str | None = None
    auth0_sub: str | None = None
    chosen_model: str | None = None
    attempted_models: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ChatCompletionOutcome:
    success: bool
    served_model: str | None
    ttft: float | None
    attempts: list[dict[str, Any]]
    error: str | None = None


def poll_agentmail_for_verification_url(
    client: httpx.Client,
    cfg: E2EConfig,
    *,
    target_email: str,
    random_tag: str,
    not_before: datetime,
    artifacts: RunArtifacts,
) -> str:
    """Poll AgentMail inbox until the Auth0 verification email for `target_email` arrives."""
    if not cfg.agentmail_api_key:
        raise RuntimeError("AGENTMAIL_API_KEY is not configured.")

    headers = {
        "Authorization": f"Bearer {cfg.agentmail_api_key}",
        "Accept": "application/json",
    }
    inbox_enc = quote(cfg.inbox_email, safe="")
    list_url = f"{cfg.agentmail_api_base}/inboxes/{inbox_enc}/messages"
    deadline = time.monotonic() + cfg.email_poll_timeout_seconds
    target_low = target_email.lower()
    cutoff = not_before - timedelta(seconds=45)
    rejected_ids: set[str] = set()

    while time.monotonic() < deadline:
        resp = client.get(
            list_url,
            headers=headers,
            params={"limit": 25, "include_spam": "true"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"AgentMail list messages failed (HTTP {resp.status_code}): {resp.text[:240]}"
            )
        payload = resp.json()
        messages = payload.get("messages") or payload.get("data") or []

        # Strictly match ONLY messages addressed to this run's exact random `+tag` email
        matched_ids: list[str] = []
        for msg in messages:
            msg_id = str(msg.get("message_id") or msg.get("id") or "").strip()
            if not msg_id or msg_id in rejected_ids:
                continue
            msg_dt = parse_iso_datetime(msg.get("timestamp") or msg.get("created_at"))
            if msg_dt is not None and msg_dt < cutoff:
                continue

            raw_to = msg.get("to") or []
            if isinstance(raw_to, str):
                raw_to = [raw_to]
            to_joined = " ".join(str(x) for x in raw_to).lower()

            if target_low in to_joined:
                matched_ids.append(msg_id)

        for candidate_id in matched_ids:
            detail_url = f"{cfg.agentmail_api_base}/inboxes/{inbox_enc}/messages/{quote(candidate_id, safe='')}"
            d_resp = client.get(detail_url, headers=headers)
            if d_resp.status_code >= 400:
                continue
            detail = d_resp.json()
            text_body = detail.get("text") or detail.get("extracted_text") or ""
            html_body = detail.get("html") or detail.get("extracted_html") or ""

            verif_url = extract_verification_url(
                text_body,
                html_body,
                auth0_domain=cfg.auth0_domain,
            )
            if verif_url:
                if candidate_id not in artifacts.agentmail_message_ids:
                    artifacts.agentmail_message_ids.append(candidate_id)
                return verif_url
            rejected_ids.add(candidate_id)

        time.sleep(cfg.email_poll_interval_seconds)

    raise TimeoutError(
        f"Timed out after {int(cfg.email_poll_timeout_seconds)}s waiting for verification email in AgentMail."
    )


def call_list_models(client: httpx.Client, api_url: str, api_key: str) -> list[str]:
    """Call GET /v1/models with the newly created API key and return model IDs."""
    resp = client.get(
        f"{api_url}/v1/models",
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "PublicAI-E2E-Monitor/1.0",
            "Accept": "application/json",
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP Error {resp.status_code} on GET /v1/models: {resp.text[:240]}")
    body = resp.json()
    items = body.get("data") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError("GET /v1/models returned empty data list.")
    model_ids = [
        str(item["id"]).strip()
        for item in items
        if isinstance(item, dict) and item.get("id")
    ]
    if not model_ids:
        raise RuntimeError("GET /v1/models contained no valid model IDs.")
    return model_ids


def call_chat_completion(
    client: httpx.Client,
    api_url: str,
    api_key: str,
    model_id: str,
    *,
    timeout_seconds: float = 30.0,
) -> float:
    """Call POST /v1/chat/completions within a bounded wall-clock timeout and return latency.

    Uses streaming TTFT first, and only falls back to non-streaming when the stream ends
    without tokens or returns an HTTP status indicating streaming is unsupported (400/422/501)
    and time remains in ``timeout_seconds``. Auth/provider errors (e.g. 401/403/404/429/5xx)
    and timeouts fail immediately so multi-model fallback does not double-wait on dead models.
    """
    budget = max(0.05, float(timeout_seconds))
    url = f"{api_url}/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "PublicAI-E2E-Monitor/1.0",
    }
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": "Respond with a single word: hello"}],
        "max_tokens": 16,
        "stream": True,
    }

    t0 = time.monotonic()
    deadline = t0 + budget
    stream_failure: str | None = None
    allow_non_stream_fallback = False

    try:
        remaining = max(0.05, deadline - time.monotonic())
        with client.stream("POST", url, headers=headers, json=payload, timeout=remaining) as resp:
            if resp.status_code == 200:
                for raw_line in resp.iter_lines():
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {budget:.1f}s waiting for stream token on "
                            f"POST /v1/chat/completions ({model_id})"
                        )
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta") or {}
                        if delta.get("content") or delta.get("reasoning_content") or delta.get("text"):
                            return time.monotonic() - t0
                stream_failure = f"POST /v1/chat/completions ({model_id}) stream ended without content tokens."
                allow_non_stream_fallback = True
            else:
                err_body = resp.read().decode("utf-8", errors="replace")[:240]
                stream_failure = (
                    f"HTTP Error {resp.status_code} on POST /v1/chat/completions ({model_id}): {err_body}"
                )
                allow_non_stream_fallback = resp.status_code in _NON_STREAM_FALLBACK_STATUS_CODES
                if not allow_non_stream_fallback:
                    raise RuntimeError(stream_failure)
    except httpx.TimeoutException as exc:
        raise TimeoutError(
            f"Timed out after {budget:.1f}s on POST /v1/chat/completions ({model_id}): {exc}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"Request error on POST /v1/chat/completions ({model_id}): {exc}"
        ) from exc

    if not allow_non_stream_fallback:
        raise RuntimeError(stream_failure or f"POST /v1/chat/completions ({model_id}) failed.")

    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise TimeoutError(
            f"Timed out after {budget:.1f}s before non-streaming fallback on "
            f"POST /v1/chat/completions ({model_id})"
        )

    payload["stream"] = False
    t1 = time.monotonic()
    try:
        resp2 = client.post(url, headers=headers, json=payload, timeout=remaining)
    except httpx.TimeoutException as exc:
        raise TimeoutError(
            f"Timed out after {budget:.1f}s on POST /v1/chat/completions ({model_id}): {exc}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"Request error on POST /v1/chat/completions ({model_id}): {exc}"
        ) from exc

    if resp2.status_code != 200:
        raise RuntimeError(
            f"HTTP Error {resp2.status_code} on POST /v1/chat/completions ({model_id}): {resp2.text[:240]}"
        )
    try:
        data = resp2.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"POST /v1/chat/completions ({model_id}) returned invalid JSON."
        ) from exc
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"POST /v1/chat/completions ({model_id}) returned no choices.")
    msg = choices[0].get("message") or {}
    if not (msg.get("content") or msg.get("reasoning_content") or choices[0].get("text")):
        raise RuntimeError(f"POST /v1/chat/completions ({model_id}) returned empty message content.")
    return time.monotonic() - t1


def _compact_attempt_reason(model_id: str, error: str | None, *, max_len: int = 80) -> str:
    """Produce a concise per-model failure fragment for multi-model summary errors."""
    text = (error or "unknown error").strip()
    redundant = f" on POST /v1/chat/completions ({model_id})"
    text = text.replace(redundant, "")
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def run_chat_completion_with_fallback(
    client: httpx.Client,
    api_url: str,
    api_key: str,
    model_ids: list[str],
    *,
    preferred_model: str,
    per_model_timeout_seconds: float = 30.0,
    total_timeout_seconds: float | None = 300.0,
    extra_secrets: list[str] | None = None,
    call_fn: Any = None,
    log_fn: Any = None,
) -> ChatCompletionOutcome:
    """Attempt eligible chat-capable models in order until one succeeds or all fail.

    Keeps ``preferred_model`` first when it is present in ``model_ids``, then tries
    all remaining listed chat-capable models in order. Bounds both per-model wall-clock
    time and optional overall step time, recording every attempted model and its
    sanitized failure reason.
    """
    candidates = select_chat_models(model_ids, preferred_model)
    per_model_cap = max(0.05, float(per_model_timeout_seconds))
    step_budget = max(0.05, float(total_timeout_seconds)) if total_timeout_seconds is not None else None
    step_deadline = (time.monotonic() + step_budget) if step_budget is not None else None
    completion_fn = call_fn or call_chat_completion

    attempts: list[dict[str, Any]] = []
    skipped_budget_models: list[str] = []

    for idx, candidate in enumerate(candidates):
        if step_deadline is not None:
            remaining_total = step_deadline - time.monotonic()
            if remaining_total <= 0.05 and attempts:
                skipped_budget_models = candidates[idx:]
                break
            model_timeout = min(per_model_cap, max(0.05, remaining_total))
        else:
            model_timeout = per_model_cap

        t_attempt = time.monotonic()
        try:
            ttft = completion_fn(
                client,
                api_url,
                api_key,
                candidate,
                timeout_seconds=model_timeout,
            )
            dur = round(max(0.0, time.monotonic() - t_attempt), 4)
            rounded_ttft = round(max(0.0, float(ttft)), 4)
            attempts.append(
                {
                    "model": candidate,
                    "success": True,
                    "ttft": rounded_ttft,
                    "duration_seconds": dur,
                    "error": None,
                }
            )
            if log_fn and idx > 0:
                log_fn(
                    f"[api_chat_completion] Succeeded via fallback model {candidate} "
                    f"(attempt {idx + 1}/{len(candidates)}, ttft={rounded_ttft:.2f}s)"
                )
            return ChatCompletionOutcome(
                success=True,
                served_model=candidate,
                ttft=rounded_ttft,
                attempts=attempts,
                error=None,
            )
        except Exception as exc:
            dur = round(max(0.0, time.monotonic() - t_attempt), 4)
            clean_err = sanitize_error_message(exc, extra_secrets=extra_secrets, max_len=240)
            attempts.append(
                {
                    "model": candidate,
                    "success": False,
                    "ttft": None,
                    "duration_seconds": dur,
                    "error": clean_err,
                }
            )
            if log_fn:
                log_fn(
                    f"[api_chat_completion] Model {candidate} failed "
                    f"(attempt {idx + 1}/{len(candidates)}, {dur:.2f}s): {clean_err}"
                )

    details = "; ".join(
        f"{a['model']} ({_compact_attempt_reason(a['model'], a['error'])})"
        for a in attempts
    )
    if skipped_budget_models and step_budget is not None:
        summary = (
            f"Chat completion failed across {len(attempts)}/{len(candidates)} eligible models "
            f"({len(skipped_budget_models)} untried after {step_budget:.1f}s step budget): {details}"
        )
    else:
        summary = f"All {len(attempts)} eligible chat models failed: {details}"

    return ChatCompletionOutcome(
        success=False,
        served_model=None,
        ttft=None,
        attempts=attempts,
        error=summary,
    )


def resolve_zuplo_bucket(client: httpx.Client, cfg: E2EConfig) -> str:
    """Resolve the active production Zuplo key bucket for `dev-portal-with-api-keys`."""
    if cfg.zuplo_bucket_name:
        return cfg.zuplo_bucket_name
    if not cfg.zuplo_api_key:
        raise RuntimeError("Missing ZUPLO_API_KEY (or ZP_DEVELOPER_API_KEY) for Zuplo cleanup.")

    account_enc = quote(cfg.zuplo_account_name, safe="")
    headers = {"Authorization": f"Bearer {cfg.zuplo_api_key}", "Accept": "application/json"}
    buckets: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = client.get(
            f"{cfg.zuplo_api_base}/accounts/{account_enc}/key-buckets",
            headers=headers,
            params={"limit": 100, "offset": offset},
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Zuplo list key-buckets failed (HTTP {resp.status_code}): {resp.text[:240]}"
            )
        body = resp.json()
        items = body.get("data") or []
        buckets.extend(items)
        total = body.get("total", len(buckets))
        offset += len(items)
        if not items or offset >= total:
            break

    project = cfg.zuplo_project_name.lower()
    is_staging = "staging" in cfg.base_url.lower() or "stg" in cfg.base_url.lower()
    positive = ("staging", "stage", "preview") if is_staging else ("production", "prod", "main", "live")
    negative = ("production", "prod", "main", "live") if is_staging else (
        "staging",
        "stage",
        "preview",
        "working-copy",
        "dev-",
        "-dev",
        "test",
    )

    def _searchable(b: dict[str, Any]) -> str:
        tags = b.get("tags") or {}
        parts = [str(b.get("name", "")), str(b.get("description") or "")]
        parts.extend(f"{k}={v}" for k, v in tags.items())
        return " ".join(parts).lower()

    project_buckets = [b for b in buckets if project in _searchable(b)]
    candidates = project_buckets or buckets

    scored: list[tuple[int, dict[str, Any]]] = []
    for b in candidates:
        hay = _searchable(b)
        score = 0
        if project in hay:
            score += 10
        if any(tok in hay for tok in positive):
            score += 5
        if any(tok in hay for tok in negative):
            score -= 10
        scored.append((score, b))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best = [b for s, b in scored if s > 0 and s == scored[0][0]]
    if len(best) == 1:
        return str(best[0]["name"])
    if len(project_buckets) == 1 and not is_staging:
        return str(project_buckets[0]["name"])

    raise RuntimeError(
        "Could not unambiguously resolve Zuplo key bucket; set ZUPLO_BUCKET_NAME explicitly."
    )


def _get_auth0_mgmt_token(
    client: httpx.Client,
    cfg: E2EConfig,
) -> tuple[str | None, str | None]:
    """Obtain an Auth0 Management API v2 access token using the canonical tenant domain."""
    mgmt_domain = cfg.effective_auth0_mgmt_domain
    tok_resp = client.post(
        f"https://{mgmt_domain}/oauth/token",
        json={
            "client_id": cfg.auth0_mgmt_client_id,
            "client_secret": cfg.auth0_mgmt_client_secret,
            "audience": f"https://{mgmt_domain}/api/v2/",
            "grant_type": "client_credentials",
        },
    )
    if tok_resp.status_code != 200:
        return None, f"Auth0 mgmt token HTTP {tok_resp.status_code}: {tok_resp.text[:160]}"
    mgmt_token = tok_resp.json().get("access_token")
    if not mgmt_token:
        return None, "Auth0 mgmt token response missing access_token"
    return str(mgmt_token), None


def cleanup_single_account(
    client: httpx.Client,
    cfg: E2EConfig,
    *,
    target_email: str,
    consumer_uuid: str | None = None,
    auth0_sub: str | None = None,
    zuplo_bucket: str | None = None,
) -> list[str]:
    """Delete a synthetic test account across Lago, Zuplo, and (optionally) Auth0 & Stripe.

    Returns a list of error strings (empty list == full success).
    """
    if not is_safe_synthetic_email(target_email, cfg.inbox_email):
        raise RuntimeError(
            f"Refusing cleanup for non-synthetic email {target_email!r} (safety guard)."
        )

    errors: list[str] = []
    resolved_uuids: set[str] = set()
    if consumer_uuid and _UUID_RE.match(consumer_uuid):
        resolved_uuids.add(consumer_uuid)

    resolved_subs: set[str] = set()
    if auth0_sub:
        resolved_subs.add(auth0_sub)

    # 1. Discover Zuplo consumer(s) matching target_email (also reveals UUID & tags.sub)
    bucket_name = zuplo_bucket
    if cfg.zuplo_api_key:
        try:
            if not bucket_name:
                bucket_name = resolve_zuplo_bucket(client, cfg)
            account_enc = quote(cfg.zuplo_account_name, safe="")
            bucket_enc = quote(bucket_name, safe="")
            z_headers = {"Authorization": f"Bearer {cfg.zuplo_api_key}", "Accept": "application/json"}
            z_resp = client.get(
                f"{cfg.zuplo_api_base}/accounts/{account_enc}/key-buckets/{bucket_enc}/consumers",
                headers=z_headers,
                params={
                    "manager-email": target_email,
                    "include-managers": "true",
                    "include-api-keys": "false",
                },
            )
            if z_resp.status_code == 200:
                for item in z_resp.json().get("data") or []:
                    name = str(item.get("name") or "").strip()
                    if name:
                        resolved_uuids.add(name)
                    sub_tag = (item.get("tags") or {}).get("sub")
                    if isinstance(sub_tag, str) and sub_tag.strip():
                        resolved_subs.add(sub_tag.strip())
            else:
                errors.append(f"Zuplo consumer lookup HTTP {z_resp.status_code}")
        except Exception as exc:
            errors.append(f"Zuplo lookup error: {exc}")
    else:
        errors.append("Missing ZUPLO_API_KEY for Zuplo cleanup")

    # 2. Discover Lago customer(s) matching target_email in case Zuplo lookup missed any
    stripe_customer_ids: set[str] = set()
    if cfg.lago_api_key:
        l_headers = {
            "Authorization": f"Bearer {cfg.lago_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if cfg.origin_secret:
            l_headers["X-PublicAI-Origin-Secret"] = cfg.origin_secret
        try:
            s_resp = client.get(
                f"{cfg.lago_api_url}/api/v1/customers",
                headers=l_headers,
                params={"search_term": target_email, "per_page": 25, "page": 1},
            )
            if s_resp.status_code == 200:
                for cust in s_resp.json().get("customers") or []:
                    if str(cust.get("email") or "").strip().lower() == target_email.lower():
                        ext_id = str(cust.get("external_id") or "").strip()
                        if ext_id:
                            resolved_uuids.add(ext_id)
                        prov_id = (cust.get("billing_configuration") or {}).get("provider_customer_id")
                        if isinstance(prov_id, str) and prov_id.startswith("cus_"):
                            stripe_customer_ids.add(prov_id)
        except Exception as exc:
            errors.append(f"Lago customer search error: {exc}")

        # Delete each resolved Lago subscription (skipping closing invoice) & Lago customer
        for ext_id in sorted(resolved_uuids):
            ext_enc = quote(ext_id, safe="")
            try:
                c_get = client.get(f"{cfg.lago_api_url}/api/v1/customers/{ext_enc}", headers=l_headers)
                if c_get.status_code == 200:
                    cust_obj = c_get.json().get("customer") or {}
                    cust_email = str(cust_obj.get("email") or "").strip().lower()
                    # Extra guard: allow deletion only if email matches target_email or placeholder
                    if cust_email and cust_email not in (
                        target_email.lower(),
                        f"{ext_id.lower()}@placeholder.com",
                    ):
                        errors.append(
                            f"Refused Lago delete for {ext_id}: unexpected email {cust_email}"
                        )
                        continue
                    prov_id = (cust_obj.get("billing_configuration") or {}).get("provider_customer_id")
                    if isinstance(prov_id, str) and prov_id.startswith("cus_"):
                        stripe_customer_ids.add(prov_id)

                # Terminate pay_as_you_go subscription first without generating a closing invoice
                client.delete(
                    f"{cfg.lago_api_url}/api/v1/subscriptions/{ext_enc}",
                    headers=l_headers,
                    params={"on_termination_invoice": "skip"},
                )

                c_del = client.delete(
                    f"{cfg.lago_api_url}/api/v1/customers/{ext_enc}",
                    headers=l_headers,
                )
                if c_del.status_code not in (200, 202, 204, 404):
                    errors.append(
                        f"Lago customer delete HTTP {c_del.status_code}: {c_del.text[:160]}"
                    )
            except Exception as exc:
                errors.append(f"Lago delete error ({ext_id}): {exc}")
    else:
        errors.append("Missing LAGO_API_KEY for Lago cleanup")

    # 3. Delete Zuplo consumer(s) (revokes API keys immediately)
    if cfg.zuplo_api_key and bucket_name:
        account_enc = quote(cfg.zuplo_account_name, safe="")
        bucket_enc = quote(bucket_name, safe="")
        z_headers = {"Authorization": f"Bearer {cfg.zuplo_api_key}", "Accept": "application/json"}
        for ext_id in sorted(resolved_uuids):
            try:
                z_del = client.delete(
                    f"{cfg.zuplo_api_base}/accounts/{account_enc}/key-buckets/{bucket_enc}/consumers/{quote(ext_id, safe='')}",
                    headers=z_headers,
                )
                if z_del.status_code not in (200, 202, 204, 404):
                    errors.append(
                        f"Zuplo consumer delete HTTP {z_del.status_code}: {z_del.text[:160]}"
                    )
            except Exception as exc:
                errors.append(f"Zuplo delete error ({ext_id}): {exc}")

    # 4. Optional Auth0 user cleanup (runs if AUTH0_MGMT_CLIENT_ID & SECRET are configured)
    if cfg.auth0_mgmt_client_id and cfg.auth0_mgmt_client_secret:
        mgmt_domain = cfg.effective_auth0_mgmt_domain
        try:
            mgmt_token, tok_err = _get_auth0_mgmt_token(client, cfg)
            if mgmt_token:
                a_headers = {"Authorization": f"Bearer {mgmt_token}", "Accept": "application/json"}
                if not resolved_subs:
                    u_resp = client.get(
                        f"https://{mgmt_domain}/api/v2/users-by-email",
                        headers=a_headers,
                        params={"email": target_email.lower()},
                    )
                    if u_resp.status_code == 200 and isinstance(u_resp.json(), list):
                        for u in u_resp.json():
                            if str(u.get("email") or "").strip().lower() == target_email.lower():
                                uid = str(u.get("user_id") or "").strip()
                                if uid:
                                    resolved_subs.add(uid)
                    else:
                        errors.append(
                            f"Auth0 user lookup HTTP {u_resp.status_code}: {u_resp.text[:160]}"
                        )
                for sub in sorted(resolved_subs):
                    a_del = client.delete(
                        f"https://{mgmt_domain}/api/v2/users/{quote(sub, safe='')}",
                        headers=a_headers,
                    )
                    if a_del.status_code not in (200, 202, 204, 404):
                        errors.append(
                            f"Auth0 user delete HTTP {a_del.status_code}: {a_del.text[:160]}"
                        )
            else:
                errors.append(tok_err or "Auth0 mgmt token unavailable")
        except Exception as exc:
            errors.append(f"Auth0 cleanup error: {exc}")

    # 5. Optional Stripe synced customer cleanup (runs if STRIPE_API_KEY is configured)
    if cfg.stripe_api_key and stripe_customer_ids:
        s_headers = {"Authorization": f"Bearer {cfg.stripe_api_key}"}
        for cus_id in sorted(stripe_customer_ids):
            try:
                s_get = client.get(f"https://api.stripe.com/v1/customers/{quote(cus_id, safe='')}", headers=s_headers)
                if s_get.status_code == 200:
                    s_obj = s_get.json()
                    if s_obj.get("deleted"):
                        continue
                    s_email = str(s_obj.get("email") or "").strip().lower()
                    if s_email and s_email != target_email.lower():
                        continue
                    client.delete(
                        f"https://api.stripe.com/v1/customers/{quote(cus_id, safe='')}",
                        headers=s_headers,
                    )
            except Exception:
                # Non-fatal optional cleanup
                pass

    return errors


def sweep_orphaned_synthetic_accounts(client: httpx.Client, cfg: E2EConfig) -> None:
    """Best-effort sweep of synthetic accounts older than `orphan_sweep_hours`."""
    if cfg.orphan_sweep_hours <= 0:
        return
    if "@" not in cfg.inbox_email:
        return
    base_local = cfg.inbox_email.split("@", 1)[0].split("+", 1)[0].strip()
    if not base_local:
        return

    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.orphan_sweep_hours)

    # 1. Sweep orphaned Lago customers (and their Zuplo/Auth0/Stripe counterparts)
    if cfg.lago_api_key and cfg.zuplo_api_key:
        try:
            bucket_name = resolve_zuplo_bucket(client, cfg)
            l_headers = {"Authorization": f"Bearer {cfg.lago_api_key}", "Accept": "application/json"}
            if cfg.origin_secret:
                l_headers["X-PublicAI-Origin-Secret"] = cfg.origin_secret
            resp = client.get(
                f"{cfg.lago_api_url}/api/v1/customers",
                headers=l_headers,
                params={"search_term": f"{base_local}+", "per_page": 50, "page": 1},
            )
            if resp.status_code == 200:
                for cust in resp.json().get("customers") or []:
                    email = str(cust.get("email") or "").strip()
                    created_dt = parse_iso_datetime(cust.get("created_at"))
                    ext_id = str(cust.get("external_id") or "").strip()
                    if (
                        email
                        and is_safe_synthetic_email(email, cfg.inbox_email)
                        and created_dt is not None
                        and created_dt < cutoff
                    ):
                        cleanup_single_account(
                            client,
                            cfg,
                            target_email=email,
                            consumer_uuid=ext_id or None,
                            zuplo_bucket=bucket_name,
                        )
        except Exception:
            # Best-effort background hygiene; never fail the primary check
            pass

    # 2. Sweep orphaned Auth0 users directly (catches users whose Lago/Zuplo records were
    #    already deleted or never created before an early failure)
    if cfg.auth0_mgmt_client_id and cfg.auth0_mgmt_client_secret:
        try:
            mgmt_domain = cfg.effective_auth0_mgmt_domain
            mgmt_token, _ = _get_auth0_mgmt_token(client, cfg)
            if not mgmt_token:
                return
            a_headers = {"Authorization": f"Bearer {mgmt_token}", "Accept": "application/json"}
            u_resp = client.get(
                f"https://{mgmt_domain}/api/v2/users",
                headers=a_headers,
                params={
                    "q": f"email:{base_local.lower()}*",
                    "search_engine": "v3",
                    "sort": "created_at:1",
                    "per_page": 50,
                    "page": 0,
                    "fields": "user_id,email,created_at",
                    "include_fields": "true",
                },
            )
            if u_resp.status_code != 200 or not isinstance(u_resp.json(), list):
                return
            deleted_count = 0
            for user in u_resp.json():
                if deleted_count >= 25:
                    break
                email = str(user.get("email") or "").strip()
                uid = str(user.get("user_id") or "").strip()
                created_dt = parse_iso_datetime(user.get("created_at"))
                if (
                    uid
                    and email
                    and is_safe_synthetic_email(email, cfg.inbox_email)
                    and created_dt is not None
                    and created_dt < cutoff
                ):
                    client.delete(
                        f"https://{mgmt_domain}/api/v2/users/{quote(uid, safe='')}",
                        headers=a_headers,
                    )
                    deleted_count += 1
        except Exception:
            # Best-effort background hygiene; never fail the primary check
            pass


def cleanup_agentmail_messages(
    client: httpx.Client,
    cfg: E2EConfig,
    message_ids: list[str],
) -> None:
    """Best-effort removal of processed verification messages from AgentMail."""
    if not cfg.agentmail_api_key or not message_ids:
        return
    headers = {"Authorization": f"Bearer {cfg.agentmail_api_key}"}
    inbox_enc = quote(cfg.inbox_email, safe="")
    for mid in message_ids:
        try:
            client.delete(
                f"{cfg.agentmail_api_base}/inboxes/{inbox_enc}/messages/{quote(mid, safe='')}",
                headers=headers,
            )
        except Exception:
            pass


_BROWSER_SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "TZ",
    "DISPLAY",
    "PLAYWRIGHT_BROWSERS_PATH",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)


def _sanitized_browser_env() -> dict[str, str]:
    """Return a minimal environment for Chromium so browser processes never inherit API secrets."""
    return {k: os.environ[k] for k in _BROWSER_SAFE_ENV_KEYS if k in os.environ}


async def _launch_browser(playwright: Any, cfg: E2EConfig) -> Any:
    launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
    browser_env = _sanitized_browser_env()
    if cfg.chromium_executable_path:
        return await playwright.chromium.launch(
            executable_path=cfg.chromium_executable_path,
            headless=not cfg.headed,
            args=launch_args,
            env=browser_env,
        )
    try:
        return await playwright.chromium.launch(headless=not cfg.headed, args=launch_args, env=browser_env)
    except Exception:
        for fallback_bin in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
            if os.path.exists(fallback_bin):
                return await playwright.chromium.launch(
                    executable_path=fallback_bin,
                    headless=not cfg.headed,
                    args=launch_args,
                    env=browser_env,
                )
        raise


async def _maybe_accept_auth0_consent(page: Any, log_fn: Any = None) -> bool:
    """If Auth0 shows an OAuth consent prompt (/u/consent), explicitly click Accept (never Decline)."""
    if "/u/consent" in page.url:
        accept_btn = page.locator('button[name="action"][value="accept"]').first
        if await accept_btn.count() > 0:
            await accept_btn.wait_for(state="visible", timeout=10000)
            if log_fn:
                log_fn(f"Accepting Auth0 consent prompt at {page.url.split('?')[0]}")
            await accept_btn.click()
            return True
    return False


async def run_e2e_pipeline(cfg: E2EConfig, *, log_fn: Any = None) -> dict[str, Any]:
    """Execute all 9 E2E steps and return the structured report dictionary."""
    from playwright.async_api import async_playwright

    def _log(msg: str) -> None:
        if log_fn:
            log_fn(msg)

    def _dlog(msg: str) -> None:
        if cfg.debug:
            _log(f"  [DEBUG] {sanitize_error_message(msg, extra_secrets=extra_secrets, max_len=1000)}")

    page_console_errors: list[str] = []
    page_http_errors: list[str] = []

    def _attach_debug_listeners(target_page: Any) -> None:
        def _on_console(msg: Any) -> None:
            if msg.type in ("error", "warning"):
                entry = f"console.{msg.type}: {msg.text}"
                page_console_errors.append(entry)
                if len(page_console_errors) > 25:
                    del page_console_errors[:-25]
                if cfg.debug and msg.type == "error":
                    _dlog(entry)

        def _on_pageerror(err: Any) -> None:
            entry = f"pageerror: {err}"
            page_console_errors.append(entry)
            if cfg.debug:
                _dlog(entry)

        def _on_resp_err(resp: Any) -> None:
            if resp.status >= 400:
                entry = f"HTTP {resp.status} {resp.request.method} {resp.url}"
                page_http_errors.append(entry)
                if len(page_http_errors) > 25:
                    del page_http_errors[:-25]
                if cfg.debug:
                    _dlog(entry)

        def _on_nav(frame: Any) -> None:
            if frame == target_page.main_frame and cfg.debug:
                _dlog(f"nav -> {frame.url}")

        target_page.on("console", _on_console)
        target_page.on("pageerror", _on_pageerror)
        target_page.on("response", _on_resp_err)
        target_page.on("framenavigated", _on_nav)

    async def _dump_page_debug(target_page: Any, label: str, *, take_screenshot: bool = False) -> str:
        """Collect sanitized URL, title, buttons, body text, and recent errors from `target_page`."""
        try:
            cur_url = sanitize_error_message(target_page.url, extra_secrets=extra_secrets, max_len=240)
        except Exception:
            cur_url = "<unavailable>"
        try:
            title = await target_page.title()
        except Exception:
            title = ""
        try:
            btns = await target_page.evaluate(
                "() => Array.from(document.querySelectorAll('button, a[role=\"button\"]'))"
                ".map(e => (e.innerText || e.getAttribute('aria-label') || '').trim())"
                ".filter(Boolean).slice(0, 20)"
            )
        except Exception:
            btns = []
        try:
            if await target_page.locator("main").count() > 0:
                txt = await target_page.inner_text("main")
            else:
                txt = await target_page.inner_text("body")
            snippet = sanitize_error_message(txt, extra_secrets=extra_secrets, max_len=400)
        except Exception:
            snippet = ""

        summary = f"url={cur_url} title={title!r} buttons={btns[:10]} text={snippet!r}"
        if cfg.debug:
            _dlog(f"state({label}): {summary}")
            if page_http_errors:
                _dlog(f"recent_http_errors({label}): {page_http_errors[-6:]}")
            if page_console_errors:
                _dlog(f"recent_console_errors({label}): {page_console_errors[-6:]}")
            if take_screenshot:
                shot_path = f"/tmp/platform_e2e_{label}.png"
                try:
                    await target_page.screenshot(path=shot_path, full_page=True)
                    _dlog(f"saved screenshot: {shot_path}")
                except Exception as s_exc:
                    _dlog(f"screenshot failed: {s_exc}")
        return summary

    t_pipeline_start = time.monotonic()
    run_start_utc = datetime.now(timezone.utc)
    test_email, random_tag = build_synthetic_email(cfg.inbox_email)
    password = generate_test_password()

    artifacts = RunArtifacts(
        test_email=test_email,
        random_tag=random_tag,
        password=password,
    )
    extra_secrets = [
        password,
        cfg.agentmail_api_key,
        cfg.lago_api_key,
        cfg.zuplo_api_key,
        cfg.auth0_mgmt_client_secret,
        cfg.stripe_api_key,
    ]

    step_records: dict[str, dict[str, Any]] = {}
    failed_core_step: str | None = None

    def _record_step(
        step: str,
        *,
        success: bool,
        duration: float,
        error: str | None = None,
        skipped: bool = False,
        ttft: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        clean_err = (
            sanitize_error_message(error, extra_secrets=extra_secrets)
            if error
            else None
        )
        rounded_dur = round(max(0.0, duration), 4)
        rounded_ttft = round(max(0.0, ttft), 4) if ttft is not None else (rounded_dur if success else None)
        record: dict[str, Any] = {
            "step": step,
            "model": step,
            "success": success,
            "skipped": skipped,
            "ttft": rounded_ttft,
            "duration_seconds": rounded_dur,
            "error": clean_err,
        }
        if extra:
            record.update(extra)
        step_records[step] = record
        status_label = "SKIPPED" if skipped else ("SUCCESS" if success else "FAILED")
        model_note = f" [model={record['chosen_model']}]" if record.get("chosen_model") else ""
        _log(f"[{step}] {status_label} ({rounded_dur:.2f}s){model_note}{' - ' + clean_err if clean_err else ''}")

    http_client = httpx.Client(timeout=30.0, follow_redirects=True)
    browser = None
    signup_ctx = None
    signin_ctx = None

    try:
        async with async_playwright() as pw:
            browser = await _launch_browser(pw, cfg)
            signup_ctx = await browser.new_context()
            page = await signup_ctx.new_page()
            _attach_debug_listeners(page)

            # --- Step 1: docs_load ---
            t0 = time.monotonic()
            try:
                resp = await page.goto(f"{cfg.base_url}/docs", wait_until="domcontentloaded", timeout=30000)
                if resp is not None and resp.status >= 400:
                    raise RuntimeError(f"GET {cfg.base_url}/docs returned HTTP {resp.status}")
                login_btn = page.get_by_role("button", name="Login").first
                await login_btn.wait_for(state="visible", timeout=25000)
                main_txt = await page.inner_text("main")
                if "Quick Start" not in main_txt and "API" not in main_txt:
                    raise RuntimeError("Docs page loaded without expected Quick Start content.")
                _record_step("docs_load", success=True, duration=time.monotonic() - t0)
            except Exception as exc:
                failed_core_step = "docs_load"
                _record_step("docs_load", success=False, duration=time.monotonic() - t0, error=str(exc))

            # --- Step 2: auth0_signup ---
            if not failed_core_step:
                t0 = time.monotonic()
                try:
                    await page.get_by_role("button", name="Login").first.click()
                    await page.wait_for_url(f"**/{cfg.auth0_domain}/**", timeout=30000)
                    signup_link = page.get_by_role("link", name="Sign up").first
                    await signup_link.wait_for(state="visible", timeout=20000)
                    await signup_link.click()
                    await page.wait_for_url("**/u/signup/**", timeout=20000)

                    email_input = page.locator('input#email, input[name="email"]').first
                    await email_input.wait_for(state="visible", timeout=15000)
                    await email_input.fill(test_email)
                    artifacts.signup_started = True
                    await page.locator('button[data-action-button-primary="true"]').first.click()

                    pw_input = page.locator('input#password, input[name="password"]').first
                    await pw_input.wait_for(state="visible", timeout=20000)
                    await pw_input.fill(password)
                    await page.locator('button[data-action-button-primary="true"]').first.click()

                    await page.wait_for_load_state("domcontentloaded", timeout=30000)

                    # Wait until redirected back to platform.publicai.co (e.g. /verify) or Auth0 prompt completes
                    deadline = time.monotonic() + 25.0
                    while time.monotonic() < deadline:
                        if await _maybe_accept_auth0_consent(page, _dlog):
                            await page.wait_for_timeout(500)
                            continue
                        cur_url = page.url
                        if cfg.base_url in cur_url and "/oauth/callback" not in cur_url:
                            break
                        err_loc = page.locator(".ulp-input-error-message, #prompt-alert").first
                        if await err_loc.count() > 0 and await err_loc.is_visible():
                            err_txt = (await err_loc.inner_text()).strip()
                            if err_txt:
                                raise RuntimeError(f"Auth0 signup rejected: {err_txt}")
                        await page.wait_for_timeout(500)
                    await _dump_page_debug(page, "after_auth0_signup")

                    _record_step("auth0_signup", success=True, duration=time.monotonic() - t0)
                except Exception as exc:
                    failed_core_step = "auth0_signup"
                    _record_step("auth0_signup", success=False, duration=time.monotonic() - t0, error=str(exc))

            # --- Step 3: email_verify ---
            if not failed_core_step:
                t0 = time.monotonic()
                try:
                    verif_url = await asyncio.to_thread(
                        poll_agentmail_for_verification_url,
                        http_client,
                        cfg,
                        target_email=test_email,
                        random_tag=random_tag,
                        not_before=run_start_utc,
                        artifacts=artifacts,
                    )
                    extra_secrets.append(verif_url)
                    v_page = await signup_ctx.new_page()
                    _attach_debug_listeners(v_page)
                    v_resp = await v_page.goto(verif_url, wait_until="networkidle", timeout=30000)
                    if v_resp is not None and v_resp.status >= 400:
                        raise RuntimeError(f"Verification link returned HTTP {v_resp.status}")
                    await _dump_page_debug(v_page, "after_email_verify")
                    body_low = (await v_page.inner_text("body")).lower()
                    if "expired" in body_low and "verif" in body_low and "verified" not in body_low:
                        raise RuntimeError("Auth0 verification page reported expired/invalid link.")
                    await v_page.close()
                    _record_step("email_verify", success=True, duration=time.monotonic() - t0)
                except Exception as exc:
                    failed_core_step = "email_verify"
                    _record_step("email_verify", success=False, duration=time.monotonic() - t0, error=str(exc))

            await signup_ctx.close()
            signup_ctx = None

            # --- Step 4: auth0_signin (fresh incognito context) ---
            signin_page = None
            wallet_api_snapshots: list[dict[str, Any]] = []

            if not failed_core_step:
                t0 = time.monotonic()
                try:
                    signin_ctx = await browser.new_context()
                    signin_page = await signin_ctx.new_page()
                    _attach_debug_listeners(signin_page)

                    async def _on_response(response: Any) -> None:
                        url_low = response.url.lower()
                        url_path = urlparse(response.url).path.rstrip("/").lower()
                        try:
                            if url_path == "/v1/developer/wallet" and response.status == 200:
                                data = await response.json()
                                if isinstance(data, dict) and "wallets" in data:
                                    wallet_api_snapshots.append(data)
                            elif any(
                                tok in url_low
                                for tok in ("/v1/developer/api-key", "consumers", "api-key")
                            ) and response.status in (200, 201):
                                ctype = (response.headers.get("content-type") or "").lower()
                                if "json" in ctype:
                                    data = await response.json()
                                    key, uuid_val, sub_val = extract_api_key_artifacts(data)
                                    if key and not artifacts.api_key:
                                        artifacts.api_key = key
                                        extra_secrets.append(key)
                                    if uuid_val and not artifacts.consumer_uuid:
                                        artifacts.consumer_uuid = uuid_val
                                    if sub_val and not artifacts.auth0_sub:
                                        artifacts.auth0_sub = sub_val
                        except Exception:
                            pass

                    signin_page.on("response", _on_response)

                    await signin_page.goto(f"{cfg.base_url}/docs", wait_until="domcontentloaded", timeout=30000)
                    login_btn = signin_page.get_by_role("button", name="Login").first
                    await login_btn.wait_for(state="visible", timeout=20000)
                    await login_btn.click()
                    await signin_page.wait_for_url(f"**/{cfg.auth0_domain}/**", timeout=30000)

                    user_input = signin_page.locator(
                        'input#username, input[name="username"], input#email'
                    ).first
                    await user_input.wait_for(state="visible", timeout=20000)
                    await user_input.fill(test_email)
                    await signin_page.locator('button[data-action-button-primary="true"]').first.click()

                    pw_input = signin_page.locator('input#password, input[name="password"]').first
                    await pw_input.wait_for(state="visible", timeout=20000)
                    await pw_input.fill(password)
                    await signin_page.locator('button[data-action-button-primary="true"]').first.click()

                    # Wait for either Auth0 consent screen (/u/consent) or redirect back to platform.publicai.co
                    deadline = time.monotonic() + 30.0
                    while time.monotonic() < deadline:
                        if await _maybe_accept_auth0_consent(signin_page, _dlog):
                            await signin_page.wait_for_timeout(500)
                            continue
                        if cfg.base_url in signin_page.url and "/oauth/callback" not in signin_page.url:
                            break
                        if "/oauth/callback" in signin_page.url and "error=" in signin_page.url:
                            break
                        await signin_page.wait_for_timeout(400)
                    await signin_page.wait_for_timeout(1500)
                    post_signin_state = await _dump_page_debug(signin_page, "after_auth0_signin")

                    if "/oauth/callback" in signin_page.url:
                        await _dump_page_debug(signin_page, "stuck_oauth_callback", take_screenshot=True)
                        raise RuntimeError(
                            f"Stuck on /oauth/callback after sign-in ({post_signin_state})"
                        )

                    if "/verify" in signin_page.url:
                        await _dump_page_debug(signin_page, "redirected_verify", take_screenshot=True)
                        raise RuntimeError(
                            "Redirected to /verify after sign-in; email verification did not complete."
                        )

                    _record_step("auth0_signin", success=True, duration=time.monotonic() - t0)
                except Exception as exc:
                    failed_core_step = "auth0_signin"
                    diag = ""
                    if signin_page is not None:
                        diag = " | " + await _dump_page_debug(signin_page, "fail_auth0_signin", take_screenshot=True)
                    _record_step("auth0_signin", success=False, duration=time.monotonic() - t0, error=f"{exc}{diag}")

            # --- Step 5: create_api_key ---
            if not failed_core_step and signin_page is not None:
                t0 = time.monotonic()
                try:
                    _dlog(f"create_api_key start url={signin_page.url}")
                    if "/settings/api-keys" not in signin_page.url:
                        await signin_page.goto(
                            f"{cfg.base_url}/settings/api-keys",
                            wait_until="domcontentloaded",
                            timeout=30000,
                        )

                    create_btn = signin_page.get_by_role("button", name="Create API Key").first
                    await create_btn.wait_for(state="visible", timeout=25000)
                    await create_btn.click()

                    # Zudoku mounts two Dialogs sharing `isOpen` when 0 keys exist; `.last` targets the topmost one
                    open_dialog = signin_page.locator('[role="dialog"][data-state="open"]').last
                    await open_dialog.wait_for(state="visible", timeout=10000)
                    desc_input = open_dialog.locator('input[name="description"]').first
                    await desc_input.wait_for(state="visible", timeout=10000)
                    await desc_input.fill(f"e2e-canary-{random_tag}")

                    gen_btn = open_dialog.locator('button:has-text("Generate Key")').first
                    await gen_btn.wait_for(state="visible", timeout=10000)
                    await gen_btn.click()

                    # Wait for key creation & consumer refetch to settle
                    deadline = time.monotonic() + 25.0
                    while time.monotonic() < deadline:
                        if artifacts.api_key:
                            break
                        # Also check DOM in case key is rendered or behind a Reveal button
                        reveal_btn = signin_page.get_by_role("button", name="Reveal").first
                        if await reveal_btn.count() > 0 and await reveal_btn.is_visible():
                            await reveal_btn.click()
                            await signin_page.wait_for_timeout(300)
                        main_txt = await signin_page.inner_text("main")
                        m = _ZPKA_RE.search(main_txt)
                        if m:
                            artifacts.api_key = m.group(0)
                            extra_secrets.append(artifacts.api_key)
                            break
                        await signin_page.wait_for_timeout(500)

                    if not artifacts.api_key:
                        raise RuntimeError(
                            "API key creation submitted on /settings/api-keys, but no zpka_... key was returned."
                        )

                    _record_step("create_api_key", success=True, duration=time.monotonic() - t0)
                except Exception as exc:
                    failed_core_step = "create_api_key"
                    diag = " | " + await _dump_page_debug(signin_page, "fail_create_api_key", take_screenshot=True)
                    _record_step("create_api_key", success=False, duration=time.monotonic() - t0, error=f"{exc}{diag}")

            # --- Step 6: wallet_balance_2usd ---
            if not failed_core_step and signin_page is not None:
                t0 = time.monotonic()
                try:
                    wallet_api_snapshots.clear()
                    await signin_page.goto(
                        f"{cfg.base_url}/account/billing",
                        wait_until="domcontentloaded",
                        timeout=30000,
                    )

                    # First-time billing load provisions Lago + Stripe + $2 wallet, so allow 45s
                    # and reload if Lago's credits_ongoing_balance briefly settles at $0.00.
                    await wait_for_wallet_balance(
                        signin_page,
                        wallet_api_snapshots,
                        expected_balance_usd=cfg.expected_balance_usd,
                        timeout_seconds=45.0,
                        dlog=_dlog,
                    )
                    await _dump_page_debug(signin_page, "after_wallet_balance")

                    _record_step("wallet_balance_2usd", success=True, duration=time.monotonic() - t0)
                except Exception as exc:
                    failed_core_step = "wallet_balance_2usd"
                    diag = " | " + await _dump_page_debug(signin_page, "fail_wallet_balance", take_screenshot=True)
                    _record_step("wallet_balance_2usd", success=False, duration=time.monotonic() - t0, error=f"{exc}{diag}")

            if signin_ctx is not None:
                await signin_ctx.close()
                signin_ctx = None
            await browser.close()
            browser = None

        # --- Step 7: api_list_models ---
        model_ids: list[str] = []
        if not failed_core_step and artifacts.api_key:
            t0 = time.monotonic()
            try:
                model_ids = await asyncio.to_thread(
                    call_list_models,
                    http_client,
                    cfg.api_url,
                    artifacts.api_key,
                )
                _record_step("api_list_models", success=True, duration=time.monotonic() - t0)
            except Exception as exc:
                failed_core_step = "api_list_models"
                _record_step("api_list_models", success=False, duration=time.monotonic() - t0, error=str(exc))

        # --- Step 8: api_chat_completion ---
        if not failed_core_step and artifacts.api_key and model_ids:
            t0 = time.monotonic()
            try:
                effective_step_timeout = cfg.chat_step_timeout_seconds
                if cfg.pipeline_timeout_seconds is not None and cfg.pipeline_timeout_seconds > 0:
                    cleanup_reserve_seconds = 25.0
                    elapsed = time.monotonic() - t_pipeline_start
                    remaining_for_chat = (
                        cfg.pipeline_timeout_seconds - elapsed - cleanup_reserve_seconds
                    )
                    effective_step_timeout = min(
                        effective_step_timeout,
                        max(5.0, remaining_for_chat),
                    )
                outcome = await asyncio.to_thread(
                    run_chat_completion_with_fallback,
                    http_client,
                    cfg.api_url,
                    artifacts.api_key,
                    model_ids,
                    preferred_model=cfg.preferred_model,
                    per_model_timeout_seconds=cfg.chat_model_timeout_seconds,
                    total_timeout_seconds=effective_step_timeout,
                    extra_secrets=extra_secrets,
                    log_fn=_log,
                )
                artifacts.chosen_model = outcome.served_model
                artifacts.attempted_models = outcome.attempts
                if outcome.success:
                    _record_step(
                        "api_chat_completion",
                        success=True,
                        duration=time.monotonic() - t0,
                        ttft=outcome.ttft,
                        extra={
                            "chosen_model": outcome.served_model,
                            "attempted_models": outcome.attempts,
                        },
                    )
                else:
                    failed_core_step = "api_chat_completion"
                    _record_step(
                        "api_chat_completion",
                        success=False,
                        duration=time.monotonic() - t0,
                        error=outcome.error or "All eligible chat models failed.",
                        extra={
                            "chosen_model": None,
                            "attempted_models": outcome.attempts,
                        },
                    )
            except Exception as exc:
                artifacts.chosen_model = None
                failed_core_step = "api_chat_completion"
                _record_step(
                    "api_chat_completion",
                    success=False,
                    duration=time.monotonic() - t0,
                    error=str(exc),
                    extra={
                        "chosen_model": None,
                        "attempted_models": artifacts.attempted_models,
                    },
                )

    finally:
        # Ensure browser resources are closed if an unexpected exception escaped
        for ctx in (signup_ctx, signin_ctx):
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass

        # Mark any unreached core journey steps as skipped
        for step in CORE_JOURNEY_STEPS:
            if step not in step_records:
                _record_step(
                    step,
                    success=False,
                    skipped=True,
                    duration=0.0,
                    error=f"Skipped due to prior failure in {failed_core_step or 'startup'}",
                )

        # --- Step 9: account_cleanup (ALWAYS runs if signup was started, unless --keep-account) ---
        t_clean = time.monotonic()
        if cfg.keep_account:
            _record_step(
                "account_cleanup",
                success=True,
                skipped=True,
                duration=0.0,
                error=None,
            )
        elif not artifacts.signup_started:
            # Still perform best-effort orphan sweep
            await asyncio.to_thread(sweep_orphaned_synthetic_accounts, http_client, cfg)
            _record_step(
                "account_cleanup",
                success=True,
                skipped=True,
                duration=time.monotonic() - t_clean,
                error=None,
            )
        else:
            try:
                cleanup_errors = await asyncio.to_thread(
                    cleanup_single_account,
                    http_client,
                    cfg,
                    target_email=artifacts.test_email,
                    consumer_uuid=artifacts.consumer_uuid,
                    auth0_sub=artifacts.auth0_sub,
                )
                await asyncio.to_thread(
                    cleanup_agentmail_messages,
                    http_client,
                    cfg,
                    artifacts.agentmail_message_ids,
                )
                await asyncio.to_thread(sweep_orphaned_synthetic_accounts, http_client, cfg)
                if cleanup_errors:
                    _record_step(
                        "account_cleanup",
                        success=False,
                        duration=time.monotonic() - t_clean,
                        error="; ".join(cleanup_errors),
                    )
                else:
                    _record_step(
                        "account_cleanup",
                        success=True,
                        duration=time.monotonic() - t_clean,
                    )
            except Exception as exc:
                _record_step(
                    "account_cleanup",
                    success=False,
                    duration=time.monotonic() - t_clean,
                    error=str(exc),
                )

        http_client.close()

    ordered_results = [step_records[s] for s in E2E_STEPS]
    core_ok = all(step_records[s]["success"] for s in CORE_JOURNEY_STEPS)
    cleanup_rec = step_records["account_cleanup"]
    cleanup_ok = bool(cleanup_rec["success"] or cleanup_rec.get("skipped"))
    overall_ok = core_ok and cleanup_ok
    total_duration = round(max(0.0, time.monotonic() - t_pipeline_start), 3)

    error_obj = None
    if not overall_ok:
        failing = [
            f"{r['step']}: {r['error']}"
            for r in ordered_results
            if not r["success"] and not r.get("skipped")
        ]
        error_obj = {
            "code": "E2E_STEPS_FAILED" if not core_ok else "E2E_CLEANUP_FAILED",
            "message": "; ".join(failing) or "Platform E2E check failed",
        }

    return {
        "success": overall_ok,
        "core_success": core_ok,
        "cleanup_success": cleanup_ok,
        "total_duration_seconds": total_duration,
        "chosen_model": artifacts.chosen_model,
        "attempted_models": artifacts.attempted_models,
        "error": error_obj,
        "results": ordered_results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run end-to-end live synthetic check against https://platform.publicai.co"
    )
    parser.add_argument("-json", "--json", action="store_true", help="Output structured JSON to stdout")
    parser.add_argument("--headed", action="store_true", help="Run Chromium in headed mode for debugging")
    parser.add_argument("--debug", action="store_true", help="Print verbose page URL/DOM/network/console diagnostics and save failure screenshots")
    parser.add_argument(
        "--keep-account",
        action="store_true",
        help="Skip deleting the synthetic test account at the end of the run",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override preferred model ID for /v1/chat/completions",
    )
    args = parser.parse_args()

    json_mode = bool(args.json)

    def _cli_log(msg: str) -> None:
        if not json_mode:
            print(msg, file=sys.stderr)

    # Load .env from health-check/ or repo root if present (without overriding active env)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(script_dir, ".env"),
        os.path.join(os.path.dirname(script_dir), ".env"),
    ):
        load_env(candidate, verbose=False)

    try:
        cfg = E2EConfig.from_env(
            headed=args.headed,
            keep_account=args.keep_account,
            debug=args.debug,
            model_override=args.model,
        )
        report = asyncio.run(run_e2e_pipeline(cfg, log_fn=_cli_log))
        if json_mode:
            print(json.dumps(report, indent=2))
        else:
            model_note = f", model={report['chosen_model']}" if report.get("chosen_model") else ""
            print(
                f"Platform E2E finished in {report['total_duration_seconds']:.2f}s — "
                f"overall={'PASS' if report['success'] else 'FAIL'} "
                f"(core={'PASS' if report['core_success'] else 'FAIL'}, "
                f"cleanup={'PASS' if report['cleanup_success'] else 'FAIL'}{model_note})"
            )
        sys.exit(0 if report["success"] else 1)
    except Exception as exc:
        clean_msg = sanitize_error_message(exc)
        if json_mode:
            fallback = {
                "success": False,
                "core_success": False,
                "cleanup_success": False,
                "total_duration_seconds": 0.0,
                "chosen_model": None,
                "attempted_models": [],
                "error": {"code": "RUNNER_EXCEPTION", "message": clean_msg},
                "results": [],
            }
            print(json.dumps(fallback, indent=2))
        else:
            print(f"Error: {clean_msg}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
