#!/usr/bin/env python3
"""Serialized, lock-bounded, per-revision, observable Alembic migration runner for OpenWebUI.

Designed to run either in an Argo CD pre-Deployment Sync hook Job (default, so
long migrations never remove serving replicas) or in an optional Deployment
initContainer.

Key safety properties and explicit limits:
- Enforces a bounded pg_try_advisory_lock wait with periodic holder diagnostics
  so waiting replicas/jobs can never hang indefinitely.
- Checks pg_stat_activity for any orphaned active Alembic SQLAlchemy backend
  (owui-mig-run:*) from a previously killed pod before running migrations.
- Configures a PostgreSQL migration-session lock_timeout via PGOPTIONS so DDL
  fails fast instead of waiting indefinitely behind live app queries and
  queuing subsequent traffic on the table. Note: lock_timeout only bounds
  waiting to ACQUIRE a lock — it does not cap how long a lock is HELD once
  acquired inside a single revision (e.g., ADD COLUMN followed by a long table
  scan before an autocommit_block()).
- Steps through pending Alembic revisions one revision at a time because
  upstream backend/open_webui/migrations/env.py (lines 108-109) calls
  alembic.context.begin_transaction() without transaction_per_migration=True.
  This provides a modest bound on cross-revision lock hold windows (earlier
  revisions commit before later revisions begin), NOT protection against long
  intra-revision locks. Trade-off: per-revision commits remove all-or-nothing
  chain semantics — a failure or 55P03 lock_timeout at revision N leaves
  revisions 1..N-1 committed while old pods keep serving (safe only when every
  intermediate revision is backward-compatible).
- Handles SIGTERM/SIGINT so graceful pod deletion aborts cleanly before
  releasing the advisory lock. Any uncommitted SQL transaction rolls back, but
  prior committed revisions and any batches already committed inside a
  revision's op.get_context().autocommit_block() (such as 5e7a2c9d4b13's
  per-100-chat backfill) STAY committed while alembic_version remains at the
  previous revision; recovering a partially applied autocommit_block() data
  migration requires either a forward re-run (if the revision is re-entrant)
  or a database snapshot restore.
- Emits step-boundary stdout logs plus end-of-run structured JSON summary logs
  and OTLP HTTP trace/metric telemetry (no in-flight periodic progress/ETA
  gauge during a single long revision; live batch progress comes from upstream
  migration log lines).
"""

import json
import os
import re
import secrets
import signal
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import psycopg2
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory


def _ensure_open_webui_on_sys_path() -> None:
    """Ensure OpenWebUI's backend directory is importable when invoked as a script file.

    Running `python3 /migrations/run-db-migrations.py` prepends `/migrations` to
    sys.path instead of the container WORKDIR (`/app/backend`), unlike `python3 -c`.
    """
    if "open_webui" in sys.modules:
        return
    for candidate in (Path.cwd(), Path("/app/backend")):
        candidate_str = str(candidate)
        if (candidate / "open_webui").is_dir() and candidate_str not in sys.path:
            sys.path.insert(0, candidate_str)


_ensure_open_webui_on_sys_path()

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
DEFAULT_DDL_LOCK_TIMEOUT = "10s"

_VALID_PG_DURATION_RE = re.compile(r"^[1-9]\d*(ms|s|min|h|d)?$")
_ZERO_PG_DURATION_RE = re.compile(r"^0+(ms|s|min|h|d)?$")
_LOCK_TIMEOUT_OPT_RE = re.compile(r"\block_timeout\s*=")


class MigrationTerminatedError(RuntimeError):
    """Raised when the migration process receives SIGTERM or SIGINT."""


class OrphanedMigrationBackendError(RuntimeError):
    """Raised when a previously killed pod left an active Alembic backend on PostgreSQL."""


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


def normalize_ddl_lock_timeout(raw_value: str | None) -> str:
    """Validate PostgreSQL lock_timeout setting; return '' when disabled ('0'/empty)."""
    if raw_value is None:
        return DEFAULT_DDL_LOCK_TIMEOUT
    val = raw_value.strip()
    if val == "" or _ZERO_PG_DURATION_RE.match(val):
        return ""
    if not _VALID_PG_DURATION_RE.match(val):
        raise ValueError(
            f"Invalid MIGRATION_DDL_LOCK_TIMEOUT value {raw_value!r}; "
            "expected a positive PostgreSQL duration such as '10s' or '10000ms', or '0' to disable."
        )
    return val


def build_pgoptions(existing_pgoptions: str | None, ddl_lock_timeout: str) -> str:
    """Merge '-c lock_timeout=<val>' into PGOPTIONS without clobbering existing options."""
    base = (existing_pgoptions or "").strip()
    if not ddl_lock_timeout:
        return base
    if _LOCK_TIMEOUT_OPT_RE.search(base):
        return base
    flag = f"-c lock_timeout={ddl_lock_timeout}"
    return f"{base} {flag}".strip() if base else flag


def _is_pg_lock_timeout_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, "pgcode", None) == "55P03":
            return True
        if "lock timeout" in str(cur).lower():
            return True
        cur = getattr(cur, "orig", None) or cur.__cause__ or cur.__context__
    return False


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


def find_orphaned_migration_backends(cur: Any) -> list[str]:
    """Detect active Alembic SQLAlchemy backends (owui-mig-run:*) left by a killed pod.

    The advisory lock sits on the separate idle psycopg2 session (owui-mig:*),
    while Alembic executes DDL/backfills on its own SQLAlchemy connection
    (owui-mig-run:*). Deleting a Job pod frees the advisory lock immediately,
    even if a long SQL statement is still executing on PostgreSQL. Checking
    pg_stat_activity after acquiring the lock prevents a retry pod from
    colliding with an orphaned migration backend.
    """
    try:
        cur.execute(
            """
            SELECT pid,
                   COALESCE(application_name, ''),
                   COALESCE(state, ''),
                   COALESCE(EXTRACT(EPOCH FROM (now() - query_start))::bigint, 0),
                   COALESCE(LEFT(query, 120), '')
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
              AND application_name LIKE 'owui-mig-run:%'
              AND state IS NOT NULL
              AND state <> 'idle'
            ORDER BY pid
            """
        )
        rows = cur.fetchall() or []
    except Exception as exc:
        print(
            f"WARNING: Could not inspect pg_stat_activity for orphaned migration backends: {exc}",
            flush=True,
        )
        return []

    findings: list[str] = []
    for row in rows:
        pid, app_name, state, age_s, query = row
        findings.append(
            f"pid={pid} app={app_name or 'unknown'} state={state or 'unknown'} "
            f"age_s={age_s} query={query!r}"
        )
    return findings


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


def _parent_revisions(rev: Any) -> list[str]:
    parents: list[str] = []
    for attr in ("down_revision", "depends_on"):
        val = getattr(rev, attr, None)
        if isinstance(val, str) and val:
            parents.append(val)
        elif isinstance(val, (tuple, list, set)):
            for item in val:
                if isinstance(item, str) and item:
                    parents.append(item)
    return parents


def plan_upgrade_targets(
    script_dir: Any, from_revs: list[str], head_revs: list[str]
) -> tuple[list[tuple[str, int]], int | None]:
    """Build an ordered list of (target_revision, covered_revision_count) steps.

    Upstream backend/open_webui/migrations/env.py (lines 108-109) calls
    alembic.context.begin_transaction() without transaction_per_migration=True,
    so a single command.upgrade(..., 'head') wraps pending revisions in one
    outer transaction until the chain completes (or until a revision enters
    op.get_context().autocommit_block(), which commits the outer transaction
    before its internal batches).

    On linear chains, this plans one target per pending revision as a modest
    bound on cross-revision lock hold windows (each revision commits before the
    next begins). Note that this does not shorten locks held within a single
    revision, and it removes all-or-nothing chain commit semantics: a failure or
    55P03 lock timeout at revision N leaves revisions 1..N-1 committed while old
    pods continue serving (acceptable only when every revision is
    backward-compatible). If a branch/merge diamond appears in the path,
    parallel branches are collapsed up to their single-head merge revision so
    command.upgrade() never fails with RangeNotAncestorError.
    """
    if head_revs and set(from_revs) == set(head_revs):
        return [], 0

    fallback_target = "heads" if len(head_revs) > 1 else "head"
    if len(head_revs) != 1 or len(from_revs) > 1:
        return [(fallback_target, 1)], None

    head_rev = head_revs[0]
    lower = from_revs[0] if len(from_revs) == 1 else "base"
    try:
        pending_desc = list(script_dir.iterate_revisions(head_rev, lower))
    except Exception:
        return [(fallback_target, 1)], None

    if not pending_desc:
        return [], 0

    chronological = list(reversed(pending_desc))
    rev_ids = [getattr(r, "revision", None) for r in chronological]
    if not all(isinstance(r, str) and r for r in rev_ids):
        return [(fallback_target, len(chronological))], len(chronological)

    pending_set = set(rev_ids)
    base_marker = from_revs[0] if from_revs else "__base__"

    parents_map: dict[str, set[str]] = {}
    remaining_children: dict[str, int] = {base_marker: 0}
    for rev_id in rev_ids:
        remaining_children[rev_id] = 0

    for rev, rev_id in zip(chronological, rev_ids):
        raw_parents = _parent_revisions(rev)
        tracked: set[str] = set()
        for parent in raw_parents:
            if parent in pending_set:
                tracked.add(parent)
            elif from_revs and parent == from_revs[0]:
                tracked.add(base_marker)
        if not tracked:
            tracked.add(base_marker)
        parents_map[rev_id] = tracked
        for parent in tracked:
            remaining_children[parent] = remaining_children.get(parent, 0) + 1

    frontier: set[str] = (
        {base_marker} if remaining_children[base_marker] > 0 else set()
    )
    targets: list[tuple[str, int]] = []
    covered_since_checkpoint = 0
    for rev_id in rev_ids:
        for parent in parents_map[rev_id]:
            remaining_children[parent] -= 1
            if remaining_children[parent] <= 0:
                frontier.discard(parent)
        frontier.add(rev_id)
        covered_since_checkpoint += 1
        if frontier == {rev_id}:
            targets.append((rev_id, covered_since_checkpoint))
            covered_since_checkpoint = 0

    if not targets or targets[-1][0] != head_rev:
        return [(fallback_target, len(chronological))], len(chronological)
    return targets, len(chronological)


def compute_pending_count(
    script_dir: Any, from_revs: list[str], head_revs: list[str]
) -> int | None:
    _targets, pending_count = plan_upgrade_targets(script_dir, from_revs, head_revs)
    return pending_count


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
    ddl_lock_timeout = normalize_ddl_lock_timeout(
        os.environ.get("MIGRATION_DDL_LOCK_TIMEOUT")
    )
    pod_name = os.environ.get("POD_NAME", "unknown")
    lock_app_name = f"owui-mig:{pod_name}"[:63]
    alembic_app_name = f"owui-mig-run:{pod_name}"[:63]

    conn = None
    lock_acquired = False
    lock_wait_s = 0.0
    migration_duration_s = 0.0
    from_revs: list[str] = []
    to_revs: list[str] = []
    head_revs: list[str] = []
    steps_planned = 0
    steps_completed = 0
    migrations_applied = 0
    current_target = ""
    status = "failed"
    err_msg = ""

    prev_sigterm = None
    prev_sigint = None
    installed_signals = False
    prev_pgoptions = os.environ.get("PGOPTIONS")
    prev_pgappname = os.environ.get("PGAPPNAME")

    def _handle_termination_signal(signum: int, _frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        raise MigrationTerminatedError(
            f"Received {sig_name}; aborting migration runner before releasing the advisory lock. "
            "Any uncommitted transaction rolls back, but prior revisions and already-committed "
            "autocommit_block() batches stay committed while alembic_version remains at the "
            "previous revision — recover via forward re-run (if re-entrant) or DB snapshot restore."
        )

    try:
        if threading.current_thread() is threading.main_thread():
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_termination_signal)
            prev_sigint = signal.signal(signal.SIGINT, _handle_termination_signal)
            installed_signals = True

        conn = psycopg2.connect(
            db_url,
            connect_timeout=connect_timeout_s,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
            application_name=lock_app_name,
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

        with conn.cursor() as cur:
            orphans = find_orphaned_migration_backends(cur)
        if orphans:
            status = "orphaned_backend"
            err_msg = (
                "Refusing to start Alembic: detected orphaned active migration backend(s) "
                f"in pg_stat_activity ({'; '.join(orphans)}). "
                "Inspect and terminate the orphaned PostgreSQL backend(s) via "
                "SELECT pg_terminate_backend(pid) before retrying."
            )
            raise OrphanedMigrationBackendError(err_msg)

        alembic_cfg = AlembicConfig(str(Path(OPEN_WEBUI_DIR) / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(Path(OPEN_WEBUI_DIR) / "migrations")
        )
        script_dir = ScriptDirectory.from_config(alembic_cfg)
        head_revs = list(script_dir.get_heads())
        from_revs = get_current_revisions(conn)
        targets, pending_count = plan_upgrade_targets(script_dir, from_revs, head_revs)
        steps_planned = len(targets)

        effective_pgoptions = build_pgoptions(prev_pgoptions, ddl_lock_timeout)
        if effective_pgoptions:
            os.environ["PGOPTIONS"] = effective_pgoptions
        os.environ["PGAPPNAME"] = alembic_app_name

        if not targets and head_revs:
            verify_target = "heads" if len(head_revs) > 1 else "head"
            print(
                f"Database already at Alembic head ({','.join(head_revs)}); "
                f"verifying with alembic upgrade {verify_target} "
                f"(ddl_lock_timeout={ddl_lock_timeout or 'disabled'})...",
                flush=True,
            )
            mig_start = time.monotonic()
            try:
                current_target = verify_target
                command.upgrade(alembic_cfg, verify_target)
            finally:
                migration_duration_s = round(time.monotonic() - mig_start, 3)
        else:
            print(
                f"Running per-revision Alembic upgrade: from={','.join(from_revs) or 'empty'} "
                f"-> target={','.join(head_revs) or 'head'} "
                f"(pending={pending_count if pending_count is not None else 'unknown'}, "
                f"steps={steps_planned}, ddl_lock_timeout={ddl_lock_timeout or 'disabled'}, "
                f"alembic_app={alembic_app_name})...",
                flush=True,
            )
            mig_start = time.monotonic()
            try:
                for idx, (target, covered_count) in enumerate(targets, start=1):
                    current_target = target
                    step_start = time.monotonic()
                    print(
                        f"[{idx}/{steps_planned}] Applying Alembic target {target} "
                        f"(revisions={covered_count})...",
                        flush=True,
                    )
                    command.upgrade(alembic_cfg, target)
                    step_dur = round(time.monotonic() - step_start, 3)
                    steps_completed += 1
                    migrations_applied += covered_count
                    print(
                        f"[{idx}/{steps_planned}] Committed Alembic target {target} "
                        f"in {step_dur:.2f}s.",
                        flush=True,
                    )
            finally:
                migration_duration_s = round(time.monotonic() - mig_start, 3)

        to_revs = get_current_revisions(conn)
        if from_revs == to_revs:
            migrations_applied = 0
        elif pending_count is not None:
            migrations_applied = pending_count
        elif migrations_applied == 0:
            migrations_applied = 1

        status = "success"
        print(
            f"OpenWebUI Alembic migrations completed in {migration_duration_s:.2f}s "
            f"(lock_wait={lock_wait_s:.2f}s, from={','.join(from_revs) or 'empty'}, "
            f"to={','.join(to_revs) or 'empty'}, steps={steps_completed}/{steps_planned}, "
            f"applied={migrations_applied}, ddl_lock_timeout={ddl_lock_timeout or 'disabled'}).",
            flush=True,
        )
        return {
            "status": status,
            "lock_wait_seconds": lock_wait_s,
            "migration_duration_seconds": migration_duration_s,
            "from_revisions": from_revs,
            "to_revisions": to_revs,
            "target_heads": head_revs,
            "steps_planned": steps_planned,
            "steps_completed": steps_completed,
            "migrations_applied": migrations_applied,
            "ddl_lock_timeout": ddl_lock_timeout or "disabled",
        }
    except MigrationTerminatedError as exc:
        status = "terminated"
        err_msg = str(exc)
        raise
    except OrphanedMigrationBackendError:
        raise
    except Exception as exc:
        if status == "failed" and _is_pg_lock_timeout_error(exc):
            status = "ddl_lock_timeout"
            err_msg = (
                f"PostgreSQL lock_timeout ({ddl_lock_timeout or 'configured'}) exceeded "
                f"while applying target {current_target or 'head'} "
                f"({steps_completed}/{steps_planned} prior steps already committed): {exc}"
            )
        elif not err_msg:
            err_msg = str(exc)
        raise
    finally:
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
        if prev_pgoptions is None:
            os.environ.pop("PGOPTIONS", None)
        else:
            os.environ["PGOPTIONS"] = prev_pgoptions
        if prev_pgappname is None:
            os.environ.pop("PGAPPNAME", None)
        else:
            os.environ["PGAPPNAME"] = prev_pgappname

        if conn is not None:
            try:
                if lock_acquired and not to_revs:
                    to_revs = get_current_revisions(conn)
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
                "steps_planned": steps_planned,
                "steps_completed": steps_completed,
                "migrations_applied": migrations_applied,
                "ddl_lock_timeout": ddl_lock_timeout or "disabled",
            },
            err_msg=err_msg,
        )


if __name__ == "__main__":
    try:
        run_migrations()
    except Exception as exc:
        print(
            f"ERROR: OpenWebUI DB migrations failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
