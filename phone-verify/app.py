"""Public AI standalone one-time phone verification gate service."""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from config import Settings
from crypto_utils import (
    PhoneValidationError,
    generate_otp,
    generate_pkce_pair,
    hash_ip,
    hash_otp,
    hash_phone,
    normalize_and_validate_phone,
    sign_cookie_payload,
    verify_cookie_payload,
    verify_otp_hash,
)
from storage import (
    CognitoOIDCClient,
    DynamoVerificationStore,
    EndUserMessagingSMSClient,
    OpenWebUIPromoter,
    PhoneAlreadyUsedError,
    RateLimitError,
    SMSSendError,
    TurnstileVerifier,
    UserAlreadyVerifiedError,
)
from templates import (
    render_error_page,
    render_needs_first_login_page,
    render_verified_page,
    render_verify_page,
)

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("phone_verify")

SESSION_COOKIE = "pv_session"
OIDC_COOKIE = "pv_oidc"


def _log_event(event: str, **fields: Any) -> None:
    record = {"ts": int(time.time()), "service": "phone-verify", "event": event, **fields}
    logger.info(json.dumps(record, separators=(",", ":")))


class SendCodeRequest(BaseModel):
    phone: str
    turnstile_token: str = ""


class VerifyCodeRequest(BaseModel):
    code: str


def _extract_client_ip(request: Request, trust_proxy: bool) -> str:
    if trust_proxy:
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _validate_same_origin(request: Request, public_base_url: str) -> None:
    """Block cross-site POST requests by validating Origin/Referer against PUBLIC_BASE_URL."""
    expected = urlparse(public_base_url)
    expected_origin = f"{expected.scheme}://{expected.netloc}".lower()

    origin = request.headers.get("origin", "").strip().lower()
    if origin:
        if origin != expected_origin:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected.")
        return

    referer = request.headers.get("referer", "").strip()
    if referer:
        ref_parsed = urlparse(referer)
        ref_origin = f"{ref_parsed.scheme}://{ref_parsed.netloc}".lower()
        if ref_origin != expected_origin:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected.")


def create_app(
    settings: Settings | None = None,
    store: Any = None,
    sms_client: Any = None,
    promoter: Any = None,
    turnstile: Any = None,
    oidc_client: Any = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    _store = store or DynamoVerificationStore(cfg)
    _sms = sms_client or EndUserMessagingSMSClient(cfg)
    _promoter = promoter or OpenWebUIPromoter(cfg)
    _turnstile = turnstile or TurnstileVerifier(cfg)
    _oidc = oidc_client or CognitoOIDCClient(cfg)

    app = FastAPI(title="Public AI Phone Verification Gate", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
            "frame-src https://challenges.cloudflare.com; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self';"
        )
        return response

    def _require_configured() -> None:
        missing = cfg.missing_required_secrets()
        if missing:
            raise HTTPException(
                status_code=503,
                detail=f"Phone verification service is not fully configured (missing: {', '.join(missing)}).",
            )

    def _get_session(request: Request) -> dict[str, Any] | None:
        if not cfg.session_secret:
            return None
        return verify_cookie_payload(cfg.session_secret, request.cookies.get(SESSION_COOKIE))

    def _require_session(request: Request) -> dict[str, Any]:
        _require_configured()
        session = _get_session(request)
        if not session or not session.get("sub") or not session.get("email"):
            raise HTTPException(status_code=401, detail="Your session has expired. Please reload the page to sign in again.")
        return session

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        missing = cfg.missing_required_secrets()
        if missing:
            return JSONResponse(status_code=503, content={"status": "not_ready", "missing": missing})
        return {"status": "ready"}

    @app.get("/auth/login")
    async def auth_login():
        _require_configured()
        meta = await _oidc.get_metadata()
        state = secrets.token_urlsafe(24)
        verifier, challenge = generate_pkce_pair()
        params = {
            "response_type": "code",
            "client_id": cfg.oauth_client_id,
            "redirect_uri": cfg.callback_url,
            "scope": "openid email profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        auth_url = f"{meta['authorization_endpoint']}?{urlencode(params)}"
        oidc_cookie = sign_cookie_payload(
            cfg.session_secret,
            {"state": state, "verifier": verifier},
            ttl_seconds=600,
        )
        resp = RedirectResponse(url=auth_url, status_code=302)
        resp.set_cookie(
            key=OIDC_COOKIE,
            value=oidc_cookie,
            max_age=600,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            path="/",
        )
        return resp

    @app.get("/auth/callback")
    async def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        _require_configured()
        if error:
            return HTMLResponse(
                render_error_page("Sign-in Failed", f"Authentication provider returned an error: {error}", "/auth/login"),
                status_code=400,
            )
        oidc_state = verify_cookie_payload(cfg.session_secret, request.cookies.get(OIDC_COOKIE))
        if not oidc_state or not code or not state or oidc_state.get("state") != state:
            return HTMLResponse(
                render_error_page("Session Expired", "Your sign-in state expired or was invalid. Please try again.", "/auth/login"),
                status_code=400,
            )
        try:
            claims = await _oidc.exchange_code_and_verify(code=code, code_verifier=oidc_state["verifier"])
        except Exception as exc:
            _log_event("oidc_callback_error", error=type(exc).__name__)
            return HTMLResponse(
                render_error_page("Sign-in Error", "Unable to complete sign-in with Cognito. Please try again.", "/auth/login"),
                status_code=400,
            )

        session_cookie = sign_cookie_payload(
            cfg.session_secret,
            {"sub": claims["sub"], "email": claims["email"]},
            ttl_seconds=cfg.session_ttl_seconds,
        )
        resp = RedirectResponse(url="/", status_code=302)
        resp.delete_cookie(OIDC_COOKIE, path="/")
        resp.set_cookie(
            key=SESSION_COOKIE,
            value=session_cookie,
            max_age=cfg.session_ttl_seconds,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            path="/",
        )
        return resp

    @app.get("/auth/logout")
    async def auth_logout():
        resp = RedirectResponse(url=cfg.chat_url, status_code=302)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        resp.delete_cookie(OIDC_COOKIE, path="/")
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        _require_configured()
        session = _get_session(request)
        if not session:
            return RedirectResponse(url="/auth/login", status_code=302)

        user_sub = session["sub"]
        email = session["email"]

        role = _promoter.get_user_role(email)
        if role in ("user", "admin"):
            return HTMLResponse(render_verified_page(email=email, chat_url=cfg.chat_url, already_active=True))

        existing_verification = _store.get_user_verification(user_sub)
        if existing_verification:
            outcome = _promoter.promote_pending_user(email)
            if outcome in ("promoted", "already_active"):
                _log_event("user_promoted_existing_verification", user_sub=user_sub, outcome=outcome)
                return HTMLResponse(render_verified_page(email=email, chat_url=cfg.chat_url, already_active=False))
            return HTMLResponse(render_needs_first_login_page(email=email, chat_url=cfg.chat_url))

        pending_otp = _store.get_otp_challenge(user_sub) is not None
        return HTMLResponse(
            render_verify_page(
                email=email,
                chat_url=cfg.chat_url,
                turnstile_site_key=cfg.turnstile_site_key,
                has_pending_otp=pending_otp,
            )
        )

    @app.post("/api/send-code")
    async def send_code(request: Request, body: SendCodeRequest):
        _validate_same_origin(request, cfg.public_base_url)
        session = _require_session(request)
        user_sub = session["sub"]
        email = session["email"]

        # Avoid sending SMS to already active or already verified accounts
        role = _promoter.get_user_role(email)
        if role in ("user", "admin"):
            return {"status": "already_active", "redirect_url": cfg.chat_url}
        if _store.get_user_verification(user_sub):
            raise HTTPException(status_code=409, detail="This account is already phone-verified. Please reload the page.")

        client_ip = _extract_client_ip(request, cfg.trust_proxy_headers)
        if not await _turnstile.verify(body.turnstile_token, remote_ip=client_ip):
            _log_event("turnstile_failed", user_sub=user_sub)
            raise HTTPException(status_code=400, detail="Human verification challenge failed. Please try again.")

        try:
            e164_phone, country_code = normalize_and_validate_phone(
                body.phone,
                allowed_countries=cfg.allowed_countries,
                blocked_countries=cfg.blocked_countries,
            )
        except PhoneValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        p_hash = hash_phone(cfg.phone_hash_pepper, e164_phone)
        if _store.is_phone_claimed(p_hash):
            _log_event("phone_already_claimed_precheck", user_sub=user_sub, country=country_code)
            raise HTTPException(
                status_code=409,
                detail="This phone number is already associated with another account.",
            )

        ip_digest = hash_ip(cfg.phone_hash_pepper, client_ip)
        try:
            _store.check_and_increment_rate_limits(
                user_sub=user_sub,
                ip_hash=ip_digest,
                phone_hash=p_hash,
            )
        except RateLimitError as exc:
            _log_event("rate_limited", user_sub=user_sub, country=country_code)
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc

        code = generate_otp()
        code_digest = hash_otp(cfg.phone_hash_pepper, user_sub, p_hash, code)
        _store.store_otp_challenge(
            user_sub=user_sub,
            phone_hash=p_hash,
            country_code=country_code,
            otp_hash=code_digest,
        )

        try:
            message_id = _sms.send_otp(e164_phone, code)
        except SMSSendError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        _log_event(
            "sms_otp_sent",
            user_sub=user_sub,
            country=country_code,
            message_id=message_id,
            dry_run=cfg.sms_dry_run,
        )
        return {"status": "sent", "expires_in": cfg.otp_ttl_seconds}

    @app.post("/api/verify-code")
    async def verify_code(request: Request, body: VerifyCodeRequest):
        _validate_same_origin(request, cfg.public_base_url)
        session = _require_session(request)
        user_sub = session["sub"]
        email = session["email"]

        code = (body.code or "").strip()
        if len(code) != 6 or not code.isdigit():
            raise HTTPException(status_code=400, detail="Please enter the 6-digit numeric verification code.")

        challenge = _store.get_otp_challenge(user_sub)
        if challenge is None:
            raise HTTPException(
                status_code=400,
                detail="Your verification code has expired or was not found. Please request a new code.",
            )

        if not verify_otp_hash(challenge.otp_hash, cfg.phone_hash_pepper, user_sub, challenge.phone_hash, code):
            attempts = _store.record_failed_attempt(user_sub)
            remaining = max(0, cfg.otp_max_attempts - attempts)
            _log_event("otp_invalid", user_sub=user_sub, attempts=attempts)
            if remaining == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Too many incorrect attempts. Please request a new verification code.",
                )
            raise HTTPException(
                status_code=400,
                detail=f"Incorrect verification code ({remaining} attempts remaining).",
            )

        try:
            _store.claim_phone_and_verify_user(
                user_sub=user_sub,
                phone_hash=challenge.phone_hash,
                country_code=challenge.country_code,
            )
        except PhoneAlreadyUsedError as exc:
            _log_event("phone_already_claimed_commit", user_sub=user_sub)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UserAlreadyVerifiedError:
            pass

        outcome = _promoter.promote_pending_user(email)
        _log_event(
            "phone_verified",
            user_sub=user_sub,
            country=challenge.country_code,
            promotion_outcome=outcome,
        )
        if outcome == "not_found":
            return {"status": "needs_first_login", "chat_url": cfg.chat_url}
        return {"status": "verified", "redirect_url": cfg.chat_url}

    @app.post("/api/activate")
    async def activate(request: Request):
        _validate_same_origin(request, cfg.public_base_url)
        session = _require_session(request)
        user_sub = session["sub"]
        email = session["email"]

        if not _store.get_user_verification(user_sub):
            raise HTTPException(status_code=403, detail="Phone verification has not been completed yet.")

        outcome = _promoter.promote_pending_user(email)
        if outcome in ("promoted", "already_active"):
            _log_event("user_promoted_on_activate", user_sub=user_sub, outcome=outcome)
            return {"status": "verified", "redirect_url": cfg.chat_url}

        raise HTTPException(
            status_code=404,
            detail="We haven't seen your first sign-in on Public AI Chat yet. Open chat, sign in once, then click Complete Activation.",
        )

    return app


app = create_app()
