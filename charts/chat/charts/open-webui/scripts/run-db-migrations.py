#!/usr/bin/env python3
"""Serialized, lock-bounded, observable Alembic migration runner for OpenWebUI.

Designed to run either in an Argo CD pre-Deployment Sync hook Job (default, so
long migrations never remove serving replicas) or in an optional Deployment
initContainer. Enforces a bounded pg_try_advisory_lock wait with periodic
holder diagnostics so waiting replicas/jobs can never hang indefinitely, and
emits structured JSON logs plus OTLP HTTP trace and metric telemetry.
"""

import json
import os
import secrets
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import psycopg2
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from open_webui.env import OPEN_WEBUI_DIR
from open_webui.internal.db import (
    extract_ssl_params_from_url,
    reattach_ssl_params_to_url,
)

DEFAULT_LOCK_KEY = 7482910451928374
DEFAULT_LOCK_TIMEOUT_SECONDS = 300.0
DEFAULT_LOCK_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_LOCK_HEARTBEAT_SECONDS = 30.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 15


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(val, minimum)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(val, minimum)


def build_db_url(raw_url: str) -> str:
    db_url = raw_url.replace("postgres://", "postgresql://")
    base_url, ssl_params = extract_ssl_params_from_url(db_url)
    if ssl_params:
        db_url = reattach_ssl_params_to_url(base_url, ssl_params)
    return db_url


def describe_lock_holder(cur: Any, lock_key: int) -> str:
    """Best-effort lookup of the PostgreSQL backend holding a 64-bit advisory lock."""
    try:
        # Compare unsigned 32-bit classid/objid as text so objid > 2^31-1 never
        # triggers PostgreSQL's "cannot cast type bigint to oid" error.
        classid = str((lock_key >> 32) & 0xFFFFFFFF)
        objid = str(lock_key & 0xFFFFFFFF)
        cur.execute(
            """
            SELECT l.pid,
                   COALESCE(a.application_name, ''),
                   COALESCE(a.state, ''),
                   COALESCE(EXTRACT(EPOCH FROM (now() - a.backend_start))::bigint, 0)
            FROM pg_locks l
            LEFT JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE l.locktype = 'advisory'
              AND l.objsubid = 1
              AND l.granted = true
              AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND l.classid::text = %s
              AND l.objid::text = %s
            LIMIT 1
            """,
            (classid, objid),
        )
        row = cur.fetchone()
        if row:
            pid, app_name, state, age_s = row
            return (
                f"holder_pid={pid} "
                f"holder_app={app_name or 'unknown'} "
                f"holder_state={state or 'unknown'} "
                f"holder_age_s={age_s}"
            )
    except Exception as exc:
        return f"holder_lookup_error={exc}"
    return "holder=unknown"


def acquire_advisory_lock(
    conn: Any,
    lock_key: int,
    timeout_s: float,
    poll_interval_s: float = DEFAULT_LOCK_POLL_INTERVAL_SECONDS,
    heartbeat_interval_s: float = DEFAULT_LOCK_HEARTBEAT_SECONDS,
) -> float:
    """Poll pg_try_advisory_lock until acquired or timeout_s expires.

    Returns the wait duration in seconds. Raises TimeoutError if the lock is not
    acquired within timeout_s so callers never hang indefinitely.
    """
    start = time.monotonic()
    deadline = start + max(timeout_s, 0.001)
    last_heartbeat = start
    print(
        f"Acquiring PostgreSQL advisory lock {lock_key} for OpenWebUI migrations "
        f"(timeout={timeout_s:g}s, poll={poll_interval_s:g}s)...",
        flush=True,
    )
    while True:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
            row = cur.fetchone()
            if row and row[0]:
                waited = round(time.monotonic() - start, 3)
                print(
                    f"Advisory lock {lock_key} acquired after {waited:.2f}s.",
                    flush=True,
                )
                return waited

            now = time.monotonic()
            if now >= deadline:
                holder = describe_lock_holder(cur, lock_key)
                elapsed = round(now - start, 2)
                raise TimeoutError(
                    f"Timed out after {elapsed:.2f}s waiting for PostgreSQL advisory lock "
                    f"{lock_key} (timeout={timeout_s:g}s; {holder}). "
                    "Another migration pod/job is still running or a stale backend holds the lock."
                )

            if now - last_heartbeat >= heartbeat_interval_s:
                holder = describe_lock_holder(cur, lock_key)
                elapsed = int(now - start)
                print(
                    f"Still waiting for PostgreSQL advisory lock {lock_key} "
                    f"(elapsed={elapsed}s/{timeout_s:g}s; {holder})...",
                    flush=True,
                )
                last_heartbeat = now

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            continue
        time.sleep(min(poll_interval_s, remaining))


def get_current_revisions(conn: Any) -> list[str]:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alembic_version')")
            row = cur.fetchone()
            if not row or row[0] is None:
                return []
            cur.execute(
                "SELECT version_num FROM public.alembic_version ORDER BY version_num"
            )
            return [r[0] for r in cur.fetchall()]
    except Exception:
        return []


def compute_pending_count(
    script_dir: Any, from_revs: list[str], head_revs: list[str]
) -> int | None:
    try:
        if head_revs and set(from_revs) == set(head_revs):
            return 0
        lower = from_revs[0] if len(from_revs) == 1 else "base"
        return sum(1 for _ in script_dir.iterate_revisions("head", lower))
    except Exception:
        return None


def _otlp_attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)[:256]}}


def emit_migration_telemetry(
    start_ts: float,
    status: str,
    lock_wait_s: float,
    migration_duration_s: float,
    attrs: dict[str, Any] | None = None,
    err_msg: str = "",
) -> None:
    """Emit structured JSON summary log + best-effort OTLP HTTP trace and gauges."""
    end_ts = time.time()
    total_dur_s = max(end_ts - start_ts, 0.001)
    ok = status == "success"
    service_name = os.getenv("OTEL_SERVICE_NAME", "openwebui-db-migrations")
    runner_mode = os.getenv("MIGRATION_RUNNER_MODE", "job")
    pod_name = os.getenv("POD_NAME", "")

    all_attrs: dict[str, Any] = {
        "runner_mode": runner_mode,
        "status": status,
        "lock_wait_seconds": round(lock_wait_s, 3),
        "migration_duration_seconds": round(migration_duration_s, 3),
        **(attrs or {}),
    }
    if pod_name:
        all_attrs["pod_name"] = pod_name

    summary: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end_ts)),
        "level": "INFO" if ok else "ERROR",
        "service": service_name,
        "job": "openwebui.db_migrations",
        "duration_ms": round(total_dur_s * 1000, 2),
        "duration_seconds": round(total_dur_s, 3),
        **all_attrs,
    }
    if err_msg:
        summary["error"] = str(err_msg)[:500]
    print(json.dumps(summary), flush=True)

    otlp_http = (os.getenv("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT") or "").strip().rstrip("/")
    if not otlp_http:
        return

    otlp_attrs = [_otlp_attr(k, v) for k, v in all_attrs.items()]
    try:
        trace_body = json.dumps(
            {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [
                                _otlp_attr("service.name", service_name),
                            ]
                        },
                        "scopeSpans": [
                            {
                                "scope": {"name": "publicai.helper_job"},
                                "spans": [
                                    {
                                        "traceId": secrets.token_hex(16),
                                        "spanId": secrets.token_hex(8),
                                        "name": "openwebui.db_migrations",
                                        "kind": 1,
                                        "startTimeUnixNano": str(int(start_ts * 1e9)),
                                        "endTimeUnixNano": str(int(end_ts * 1e9)),
                                        "attributes": otlp_attrs,
                                        "status": {
                                            "code": 1 if ok else 2,
                                            "message": "" if ok else str(err_msg)[:200],
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        ).encode("utf-8")
        urllib.request.urlopen(
            urllib.request.Request(
                f"{otlp_http}/v1/traces",
                data=trace_body,
                method="POST",
                headers={"Content-Type": "application/json"},
            ),
            timeout=4,
        ).close()
    except Exception:
        pass

    try:
        now_ns = str(int(end_ts * 1e9))
        job_attr = [_otlp_attr("job", service_name)]
        detail_attrs = [
            _otlp_attr("job", service_name),
            _otlp_attr("status", status),
            _otlp_attr("runner_mode", runner_mode),
        ]
        metrics_body = json.dumps(
            {
                "resourceMetrics": [
                    {
                        "resource": {
                            "attributes": [
                                _otlp_attr("service.name", service_name),
                            ]
                        },
                        "scopeMetrics": [
                            {
                                "scope": {"name": "publicai.helper_job"},
                                "metrics": [
                                    {
                                        "name": "helper_job_last_run_status",
                                        "gauge": {
                                            "dataPoints": [
                                                {
                                                    "timeUnixNano": now_ns,
                                                    "asInt": "1" if ok else "0",
                                                    "attributes": job_attr,
                                                }
                                            ]
                                        },
                                    },
                                    {
                                        "name": "helper_job_last_duration_seconds",
                                        "gauge": {
                                            "dataPoints": [
                                                {
                                                    "timeUnixNano": now_ns,
                                                    "asDouble": round(total_dur_s, 3),
                                                    "attributes": job_attr,
                                                }
                                            ]
                                        },
                                    },
                                    {
                                        "name": "openwebui_db_migration_duration_seconds",
                                        "gauge": {
                                            "dataPoints": [
                                                {
                                                    "timeUnixNano": now_ns,
                                                    "asDouble": round(
                                                        migration_duration_s, 3
                                                    ),
                                                    "attributes": detail_attrs,
                                                }
                                            ]
                                        },
                                    },
                                    {
                                        "name": "openwebui_db_migration_lock_wait_seconds",
                                        "gauge": {
                                            "dataPoints": [
                                                {
                                                    "timeUnixNano": now_ns,
                                                    "asDouble": round(lock_wait_s, 3),
                                                    "attributes": detail_attrs,
                                                }
                                            ]
                                        },
                                    },
                                ],
                            }
                        ],
                    }
                ]
            }
        ).encode("utf-8")
        urllib.request.urlopen(
            urllib.request.Request(
                f"{otlp_http}/v1/metrics",
                data=metrics_body,
                method="POST",
                headers={"Content-Type": "application/json"},
            ),
            timeout=4,
        ).close()
    except Exception:
        pass


def run_migrations() -> dict[str, Any]:
    start_ts = time.time()
    db_url = build_db_url(os.environ["DATABASE_URL"])
    lock_key = _env_int("MIGRATION_ADVISORY_LOCK_KEY", DEFAULT_LOCK_KEY, minimum=1)
    lock_timeout_s = _env_float(
        "MIGRATION_LOCK_TIMEOUT_SECONDS", DEFAULT_LOCK_TIMEOUT_SECONDS, minimum=1.0
    )
    poll_interval_s = _env_float(
        "MIGRATION_LOCK_POLL_INTERVAL_SECONDS",
        DEFAULT_LOCK_POLL_INTERVAL_SECONDS,
        minimum=0.1,
    )
    heartbeat_s = _env_float(
        "MIGRATION_LOCK_HEARTBEAT_SECONDS",
        DEFAULT_LOCK_HEARTBEAT_SECONDS,
        minimum=1.0,
    )
    connect_timeout_s = _env_int(
        "MIGRATION_CONNECT_TIMEOUT_SECONDS",
        DEFAULT_CONNECT_TIMEOUT_SECONDS,
        minimum=1,
    )
    pod_name = os.environ.get("POD_NAME", "unknown")
    app_name = f"owui-mig:{pod_name}"[:63]

    conn = None
    lock_acquired = False
    lock_wait_s = 0.0
    migration_duration_s = 0.0
    from_revs: list[str] = []
    to_revs: list[str] = []
    head_revs: list[str] = []
    migrations_applied = 0
    status = "failed"
    err_msg = ""

    try:
        conn = psycopg2.connect(
            db_url,
            connect_timeout=connect_timeout_s,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
            application_name=app_name,
        )
        conn.autocommit = True

        lock_wait_start = time.monotonic()
        try:
            lock_wait_s = acquire_advisory_lock(
                conn,
                lock_key=lock_key,
                timeout_s=lock_timeout_s,
                poll_interval_s=poll_interval_s,
                heartbeat_interval_s=heartbeat_s,
            )
            lock_acquired = True
        except TimeoutError as exc:
            lock_wait_s = round(time.monotonic() - lock_wait_start, 3)
            status = "lock_timeout"
            err_msg = str(exc)
            raise

        alembic_cfg = AlembicConfig(str(Path(OPEN_WEBUI_DIR) / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(Path(OPEN_WEBUI_DIR) / "migrations")
        )
        script_dir = ScriptDirectory.from_config(alembic_cfg)
        head_revs = list(script_dir.get_heads())
        from_revs = get_current_revisions(conn)
        pending_count = compute_pending_count(script_dir, from_revs, head_revs)

        if pending_count == 0 and head_revs:
            print(
                f"Database already at Alembic head ({','.join(head_revs)}); "
                "verifying with alembic upgrade head...",
                flush=True,
            )
        else:
            print(
                f"Running Alembic upgrade head: from={','.join(from_revs) or 'empty'} "
                f"-> target={','.join(head_revs) or 'head'} "
                f"(pending={pending_count if pending_count is not None else 'unknown'})...",
                flush=True,
            )

        mig_start = time.monotonic()
        try:
            command.upgrade(alembic_cfg, "head")
        finally:
            migration_duration_s = round(time.monotonic() - mig_start, 3)

        to_revs = get_current_revisions(conn)
        if from_revs == to_revs:
            migrations_applied = 0
        elif pending_count is not None:
            migrations_applied = pending_count
        else:
            migrations_applied = 1

        status = "success"
        print(
            f"OpenWebUI Alembic migrations completed in {migration_duration_s:.2f}s "
            f"(lock_wait={lock_wait_s:.2f}s, from={','.join(from_revs) or 'empty'}, "
            f"to={','.join(to_revs) or 'empty'}, applied={migrations_applied}).",
            flush=True,
        )
        return {
            "status": status,
            "lock_wait_seconds": lock_wait_s,
            "migration_duration_seconds": migration_duration_s,
            "from_revisions": from_revs,
            "to_revisions": to_revs,
            "target_heads": head_revs,
            "migrations_applied": migrations_applied,
        }
    except Exception as exc:
        if not err_msg:
            err_msg = str(exc)
        raise
    finally:
        if conn is not None:
            try:
                if lock_acquired:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
            finally:
                conn.close()
        emit_migration_telemetry(
            start_ts=start_ts,
            status=status,
            lock_wait_s=lock_wait_s,
            migration_duration_s=migration_duration_s,
            attrs={
                "lock_key": str(lock_key),
                "from_revisions": ",".join(from_revs) or "empty",
                "to_revisions": ",".join(to_revs) or "empty",
                "target_heads": ",".join(head_revs) or "unknown",
                "migrations_applied": migrations_applied,
            },
            err_msg=err_msg,
        )


if __name__ == "__main__":
    try:
        run_migrations()
    except Exception as exc:
        print(f"ERROR: OpenWebUI DB migrations failed: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
