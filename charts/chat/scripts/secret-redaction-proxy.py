#!/usr/bin/env python3
"""Lightweight HTTP/WebSocket reverse proxy sidecar for Open WebUI.

Implements Option A secret redaction for uploaded files:
  - Passes all non-upload HTTP traffic (including POST /api/chat/completions
    SSE streams) and WebSocket traffic (/ws/socket.io) straight through to
    Open WebUI without altering prompts or buffering streams.
  - Intercepts POST /api/v1/files/ (multipart/form-data) uploads in memory,
    masks high-confidence API keys / private keys inside plaintext, code,
    config, and ZIP text entries (preserving first 6-8 + last 4 chars with
    '********' in the middle), and forwards the sanitized payload to Open WebUI
    so raw secrets never touch S3, Tika, or pgvector.
  - Binary files (images, PDFs, Office docs, etc.) are passed through untouched.
    Any text extracted from them by Tika is still caught by the PostgreSQL
    BEFORE INSERT OR UPDATE triggers installed by config-syncer.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import secrets
import sys
import time
import zipfile
from typing import Any

import httpx
import uvicorn
from starlette.datastructures import UploadFile
from starlette.requests import Request
import websockets
from websockets.exceptions import ConnectionClosed

def _parse_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    raw = raw.strip()
    try:
        return int(raw)
    except ValueError:
        val = float(raw)
        if not val.is_integer():
            raise ValueError(f"{name} must be an integer, got {raw!r}")
        return int(val)


UPSTREAM_HOST = os.environ.get("REDACTION_PROXY_UPSTREAM_HOST", "127.0.0.1")
UPSTREAM_PORT = _parse_env_int("REDACTION_PROXY_UPSTREAM_PORT", 8080)
LISTEN_HOST = os.environ.get("REDACTION_PROXY_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = _parse_env_int("REDACTION_PROXY_LISTEN_PORT", 8081)
MAX_SCAN_BYTES = _parse_env_int("REDACTION_PROXY_MAX_SCAN_BYTES", 50 * 1024 * 1024)
MAX_ZIP_UNCOMPRESSED_BYTES = _parse_env_int(
    "REDACTION_PROXY_MAX_ZIP_UNCOMPRESSED_BYTES", 100 * 1024 * 1024
)
MAX_ZIP_ENTRIES = _parse_env_int("REDACTION_PROXY_MAX_ZIP_ENTRIES", 10000)
UPSTREAM_HTTP_BASE = f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}"
UPSTREAM_WS_BASE = f"ws://{UPSTREAM_HOST}:{UPSTREAM_PORT}"

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

# Fast-path guard matching the PostgreSQL trigger marker check.
FAST_PATH_RE = re.compile(
    r"(?:sk-|[sr]k_live_|AIzaSy|AKIA|ASIA|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|"
    r"xox[baprs]-|gsk_|hf_|pplx-|r8_|xai-|PMAK-|POSTMAN_|SG\.|"
    r"[A-Za-z0-9]{3}8Q~[A-Za-z0-9._~-]{30}|BEGIN [A-Z0-9 ]*PRIVATE KEY|"
    r"[0-9]{8,10}:[A-Za-z0-9_-]{35})"
)
FAST_PATH_ENV_RE = re.compile(
    r"(?:API_KEY|API_SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|BOT_TOKEN|"
    r"CLIENT_SECRET|PRIVATE_KEY|JWT_SECRET|ENCRYPTION_KEY)\s*[\"']?\s*[:=]",
    re.IGNORECASE,
)

# Ordered secret redaction patterns (high-precision, strictly idempotent because
# matched token bodies never contain '*').
PEM_PRIVATE_KEY_RE = re.compile(
    r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----).*?(-----END [A-Z0-9 ]*PRIVATE KEY-----)",
    re.DOTALL,
)

SECRET_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "anthropic",
        re.compile(r"(^|[^A-Za-z0-9_-])(sk-ant-a)[A-Za-z0-9_-]{24,}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "openai_prefixed",
        re.compile(
            r"(^|[^A-Za-z0-9_-])(sk-(?:proj|svca|admi)-?)[A-Za-z0-9_-]{20,}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_-]|$)"
        ),
    ),
    (
        "openai_deepseek_legacy",
        re.compile(r"(^|[^A-Za-z0-9_-])(sk-[A-Za-z0-9]{5})[A-Za-z0-9_-]{20,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "google_api",
        re.compile(
            r"(^|[^A-Za-z0-9_-])(AIzaSy[A-Za-z0-9_-]{2})[A-Za-z0-9_-]{27}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_-]|$)"
        ),
    ),
    (
        "aws_access_key",
        re.compile(r"(^|[^A-Z0-9])((?:AKIA|ASIA)[A-Z0-9]{2})[A-Z0-9]{10}([A-Z0-9]{4})(?=[^A-Z0-9]|$)"),
    ),
    (
        "azure_client_secret",
        re.compile(
            r"(^|[^A-Za-z0-9._~-])([A-Za-z0-9]{3}8Q~)[A-Za-z0-9._~-]{30}([A-Za-z0-9._~-]{4})(?=[^A-Za-z0-9._~-]|$)"
        ),
    ),
    (
        "github_pat",
        re.compile(r"(^|[^A-Za-z0-9_-])(github_p)[A-Za-z0-9_]{30,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "github_classic",
        re.compile(r"(^|[^A-Za-z0-9_-])(gh[pousr]_[A-Za-z0-9]{2})[A-Za-z0-9]{26,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "gitlab_pat",
        re.compile(
            r"(^|[^A-Za-z0-9_-])(glpat-[A-Za-z0-9_-]{2})[A-Za-z0-9_-]{14,}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_-]|$)"
        ),
    ),
    (
        "stripe_live",
        re.compile(r"(^|[^A-Za-z0-9_-])([sr]k_live_)[A-Za-z0-9]{16,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "slack",
        re.compile(r"(^|[^A-Za-z0-9_-])(xox[baprs]-[A-Za-z0-9]{2})[A-Za-z0-9-]{20,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "groq",
        re.compile(r"(^|[^A-Za-z0-9_-])(gsk_[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "huggingface",
        re.compile(r"(^|[^A-Za-z0-9_-])(hf_[A-Za-z0-9]{3})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "perplexity",
        re.compile(r"(^|[^A-Za-z0-9_-])(pplx-[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "replicate",
        re.compile(r"(^|[^A-Za-z0-9_-])(r8_[A-Za-z0-9]{3})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "xai",
        re.compile(r"(^|[^A-Za-z0-9_-])(xai-[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "postman_pmak",
        re.compile(r"(^|[^A-Za-z0-9_-])(PMAK-[A-Za-z0-9]{3})[A-Za-z0-9-]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "postman_legacy",
        re.compile(r"(^|[^A-Za-z0-9_-])(POSTMAN_)[A-Za-z0-9._-]{24,}([A-Za-z0-9]{4})(?=[^A-Za-z0-9_-]|$)"),
    ),
    (
        "sendgrid",
        re.compile(
            r"(^|[^A-Za-z0-9_.-])(SG\.[A-Za-z0-9_-]{3})[A-Za-z0-9_.-]{40,}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_.-]|$)"
        ),
    ),
    (
        "telegram_bot",
        re.compile(
            r"(^|[^A-Za-z0-9_:-])([0-9]{6})[0-9]{2,4}:[A-Za-z0-9_-]{31}([A-Za-z0-9_-]{4})(?=[^A-Za-z0-9_-]|$)"
        ),
    ),
)

ENV_ASSIGNMENT_RE = re.compile(
    r"((?:[A-Z0-9_]*(?:API_KEY|API_SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|"
    r"BOT_TOKEN|CLIENT_SECRET|PRIVATE_KEY|JWT_SECRET|ENCRYPTION_KEY))"
    r"\s*[\"']?\s*[:=]\s*[\"']?)"
    r"(?!your[_-]|dummy|example|placeholder|changeme|replace[_-]|test[_-]|fake[_-]|xxx)"
    r"([A-Za-z0-9/+._~-]{6})[A-Za-z0-9/+._~-]{18,}([A-Za-z0-9/+._~-]{4})(?=[^A-Za-z0-9/+._~-]|$)",
    re.IGNORECASE,
)


def redact_secrets_text(text: str) -> tuple[str, int]:
    """Return (redacted_text, replacement_count). Strictly idempotent."""
    if not text or len(text) < 20:
        return text, 0
    if not (FAST_PATH_RE.search(text) or FAST_PATH_ENV_RE.search(text)):
        return text, 0

    total = 0
    out = text

    if "PRIVATE KEY-----" in out:
        out, n = PEM_PRIVATE_KEY_RE.subn(
            lambda m: f"{m.group(1)}\n********REDACTED_PRIVATE_KEY********\n{m.group(2)}",
            out,
        )
        total += n

    for _name, pattern in SECRET_TOKEN_PATTERNS:
        out, n = pattern.subn(r"\1\2********\3", out)
        total += n

    out, n = ENV_ASSIGNMENT_RE.subn(r"\1\2********\3", out)
    total += n

    return out, total


def _is_likely_text(raw: bytes) -> bool:
    if not raw or b"\x00" in raw[:8192]:
        return False
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def redact_uploaded_bytes(filename: str, raw: bytes) -> tuple[bytes, int]:
    """Redact API keys inside uploaded plaintext/code/config files or ZIP archives.

    Returns (sanitized_bytes, redaction_count). Binary files are returned unchanged.
    """
    if not raw or len(raw) > MAX_SCAN_BYTES:
        return raw, 0

    lower_name = (filename or "").lower()
    is_zip = lower_name.endswith(".zip") or raw[:4] == b"PK\x03\x04"

    if is_zip:
        try:
            in_zf = zipfile.ZipFile(io.BytesIO(raw), "r")
        except zipfile.BadZipFile:
            return raw, 0

        infos = in_zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            return raw, 0
        if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED_BYTES:
            return raw, 0

        total_hits = 0
        entry_payloads: list[tuple[zipfile.ZipInfo, bytes]] = []
        for info in infos:
            entry_bytes = in_zf.read(info.filename)
            if not info.is_dir() and _is_likely_text(entry_bytes):
                txt = entry_bytes.decode("utf-8")
                redacted_txt, hits = redact_secrets_text(txt)
                if hits > 0:
                    entry_bytes = redacted_txt.encode("utf-8")
                    total_hits += hits
            entry_payloads.append((info, entry_bytes))

        if total_hits == 0:
            return raw, 0

        out_buf = io.BytesIO()
        with zipfile.ZipFile(out_buf, "w") as out_zf:
            for info, entry_bytes in entry_payloads:
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                out_zf.writestr(new_info, entry_bytes)
        return out_buf.getvalue(), total_hits

    if not _is_likely_text(raw):
        return raw, 0

    txt = raw.decode("utf-8")
    redacted_txt, hits = redact_secrets_text(txt)
    if hits == 0:
        return raw, 0
    return redacted_txt.encode("utf-8"), hits


def _log_event(event: str, **fields: Any) -> None:
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "service": "openwebui-secret-redaction-proxy",
        "event": event,
        **fields,
    }
    print(json.dumps(payload), flush=True)


def _encode_multipart_form_data(
    data_fields: list[tuple[str, str]],
    file_fields: list[tuple[str, tuple[str, bytes, str]]],
) -> tuple[bytes, str]:
    """Encode multipart/form-data preserving duplicate keys, filenames, and binary bytes."""
    boundary = f"----PublicAIRedactionProxy{secrets.token_hex(16)}"
    b_boundary = boundary.encode("ascii")
    parts: list[bytes] = []

    def _escape_disp(val: str) -> str:
        return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")

    for name, value in data_fields:
        parts.append(
            b"--" + b_boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{_escape_disp(name)}"\r\n\r\n'.encode("utf-8")
            + value.encode("utf-8")
            + b"\r\n"
        )

    for name, (fname, raw_bytes, ctype) in file_fields:
        safe_ctype = (ctype or "application/octet-stream").replace("\r", "").replace("\n", "")
        parts.append(
            b"--" + b_boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{_escape_disp(name)}"; filename="{_escape_disp(fname)}"\r\n'.encode("utf-8")
            + f"Content-Type: {safe_ctype}\r\n\r\n".encode("latin-1")
            + raw_bytes
            + b"\r\n"
        )

    parts.append(b"--" + b_boundary + b"--\r\n")
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _filter_headers(
    raw_headers: list[tuple[bytes, bytes]],
    *,
    drop_content_length: bool = False,
    drop_content_type: bool = False,
) -> list[tuple[bytes, bytes]]:
    extra_drop = set(HOP_BY_HOP_HEADERS)
    if drop_content_length:
        extra_drop.add("content-length")
    if drop_content_type:
        extra_drop.add("content-type")
    out: list[tuple[bytes, bytes]] = []
    for k, v in raw_headers:
        kl = k.decode("latin-1").lower()
        if kl in extra_drop:
            continue
        out.append((k, v))
    return out


class SecretRedactionProxyApp:
    """Pure ASGI reverse proxy with streaming HTTP, WebSocket, and upload redaction."""

    def __init__(self, upstream_http: str = UPSTREAM_HTTP_BASE, upstream_ws: str = UPSTREAM_WS_BASE) -> None:
        self.upstream_http = upstream_http.rstrip("/")
        self.upstream_ws = upstream_ws.rstrip("/")
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.upstream_http,
                timeout=httpx.Timeout(connect=10.0, read=None, write=120.0, pool=10.0),
                limits=httpx.Limits(max_connections=500, max_keepalive_connections=100),
                follow_redirects=False,
            )
        return self._client

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope["type"]
        if scope_type == "lifespan":
            await self._handle_lifespan(receive, send)
        elif scope_type == "http":
            await self._handle_http(scope, receive, send)
        elif scope_type == "websocket":
            await self._handle_websocket(scope, receive, send)

    async def _handle_lifespan(self, receive: Any, send: Any) -> None:
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                self._get_client()
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                if self._client is not None:
                    await self._client.aclose()
                    self._client = None
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _send_plain(self, send: Any, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def _handle_http(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "/")
        method = scope.get("method", "GET").upper()

        if path == "/_proxy/health":
            await self._send_plain(send, 200, b"ok")
            return

        if path == "/_proxy/ready":
            try:
                resp = await self._get_client().get("/ready", timeout=5.0)
                await self._send_plain(send, resp.status_code, resp.content)
            except Exception:
                await self._send_plain(send, 503, b"upstream not ready")
            return

        headers_raw: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
        content_type = ""
        for k, v in headers_raw:
            if k.lower() == b"content-type":
                content_type = v.decode("latin-1").lower()
                break

        # Intercept ONLY multipart file uploads to /api/v1/files(/).
        if method == "POST" and path.rstrip("/") == "/api/v1/files" and content_type.startswith("multipart/form-data"):
            await self._handle_file_upload(scope, receive, send)
            return

        await self._proxy_http_stream(scope, receive, send)

    async def _handle_file_upload(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        request = Request(scope, receive)
        form = await request.form()

        data_fields: list[tuple[str, str]] = []
        file_fields: list[tuple[str, tuple[str, bytes, str]]] = []
        total_redactions = 0
        redacted_files = 0

        try:
            for field_name, value in form.multi_items():
                if isinstance(value, UploadFile):
                    raw = await value.read()
                    fname = value.filename or "upload"
                    ctype = value.content_type or "application/octet-stream"
                    sanitized, hits = redact_uploaded_bytes(fname, raw)
                    if hits > 0:
                        total_redactions += hits
                        redacted_files += 1
                    file_fields.append((field_name, (fname, sanitized, ctype)))
                else:
                    data_fields.append((field_name, str(value)))
        finally:
            await form.close()

        if total_redactions > 0:
            _log_event(
                "file_upload_secrets_redacted",
                redacted_files=redacted_files,
                redaction_count=total_redactions,
            )

        qs = scope.get("query_string", b"").decode("latin-1")
        target = f"{scope['path']}?{qs}" if qs else scope["path"]
        fwd_headers = _filter_headers(
            list(scope.get("headers") or []),
            drop_content_length=True,
            drop_content_type=True,
        )

        body_bytes, multipart_ct = _encode_multipart_form_data(data_fields, file_fields)
        fwd_headers.append((b"content-type", multipart_ct.encode("ascii")))
        fwd_headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

        client = self._get_client()
        async with client.stream(
            "POST",
            target,
            headers=fwd_headers,
            content=body_bytes,
        ) as upstream_resp:
            resp_headers = _filter_headers(upstream_resp.headers.raw)
            await send(
                {
                    "type": "http.response.start",
                    "status": upstream_resp.status_code,
                    "headers": resp_headers,
                }
            )
            async for chunk in upstream_resp.aiter_raw():
                if chunk:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _proxy_http_stream(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        qs = scope.get("query_string", b"").decode("latin-1")
        target = f"{scope['path']}?{qs}" if qs else scope["path"]
        method = scope.get("method", "GET").upper()
        fwd_headers = _filter_headers(list(scope.get("headers") or []))

        async def _req_body_iter():
            while True:
                event = await receive()
                etype = event["type"]
                if etype == "http.request":
                    body = event.get("body", b"")
                    if body:
                        yield body
                    if not event.get("more_body", False):
                        break
                elif etype == "http.disconnect":
                    break

        content = _req_body_iter() if method not in ("GET", "HEAD", "OPTIONS") else None
        client = self._get_client()
        try:
            async with client.stream(method, target, headers=fwd_headers, content=content) as upstream_resp:
                resp_headers = _filter_headers(upstream_resp.headers.raw)
                await send(
                    {
                        "type": "http.response.start",
                        "status": upstream_resp.status_code,
                        "headers": resp_headers,
                    }
                )
                async for chunk in upstream_resp.aiter_raw():
                    if chunk:
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except httpx.HTTPError as exc:
            _log_event("upstream_http_error", path=scope.get("path", ""), error=str(exc)[:200])
            await self._send_plain(send, 502, b"Bad Gateway")

    async def _handle_websocket(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        qs = scope.get("query_string", b"").decode("latin-1")
        target = f"{self.upstream_ws}{scope['path']}?{qs}" if qs else f"{self.upstream_ws}{scope['path']}"

        skip_ws = HOP_BY_HOP_HEADERS | {
            "sec-websocket-key",
            "sec-websocket-version",
            "sec-websocket-extensions",
            "sec-websocket-protocol",
            "host",
        }
        additional_headers = [
            (k.decode("latin-1"), v.decode("latin-1"))
            for k, v in (scope.get("headers") or [])
            if k.decode("latin-1").lower() not in skip_ws
        ]
        subprotocols = list(scope.get("subprotocols") or [])

        # Wait for client websocket.connect
        connect_msg = await receive()
        if connect_msg["type"] != "websocket.connect":
            return

        try:
            async with websockets.connect(
                target,
                additional_headers=additional_headers,
                subprotocols=subprotocols or None,
                max_size=None,
                ping_interval=None,
            ) as upstream_ws:
                accept_msg: dict[str, Any] = {"type": "websocket.accept"}
                if upstream_ws.subprotocol:
                    accept_msg["subprotocol"] = upstream_ws.subprotocol
                await send(accept_msg)

                async def _client_to_upstream() -> None:
                    while True:
                        msg = await receive()
                        mtype = msg["type"]
                        if mtype == "websocket.receive":
                            if msg.get("text") is not None:
                                await upstream_ws.send(msg["text"])
                            elif msg.get("bytes") is not None:
                                await upstream_ws.send(msg["bytes"])
                        elif mtype == "websocket.disconnect":
                            await upstream_ws.close(code=msg.get("code", 1000))
                            return

                async def _upstream_to_client() -> None:
                    try:
                        async for data in upstream_ws:
                            if isinstance(data, str):
                                await send({"type": "websocket.send", "text": data})
                            else:
                                await send({"type": "websocket.send", "bytes": data})
                    except ConnectionClosed as exc:
                        await send({"type": "websocket.close", "code": exc.code or 1000})
                        return
                    await send({"type": "websocket.close", "code": 1000})

                c2u = asyncio.create_task(_client_to_upstream())
                u2c = asyncio.create_task(_upstream_to_client())
                done, pending = await asyncio.wait({c2u, u2c}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                for task in done:
                    exc = task.exception()
                    if exc and not isinstance(exc, (ConnectionClosed, asyncio.CancelledError)):
                        _log_event("websocket_relay_error", error=str(exc)[:200])
        except Exception as exc:
            _log_event("upstream_ws_connect_error", path=scope.get("path", ""), error=str(exc)[:200])
            await send({"type": "websocket.close", "code": 1011})


app = SecretRedactionProxyApp()

if __name__ == "__main__":
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        log_level=os.environ.get("REDACTION_PROXY_LOG_LEVEL", "warning"),
        access_log=False,
        ws="auto",
    )
