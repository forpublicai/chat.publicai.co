import os
import re
import sys
import json
import time
import signal
from datetime import datetime, timezone
import subprocess
import threading
import logging
import secrets
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler

# Thread safety lock
data_lock = threading.Lock()

# Custom JSON Logger setup
class JsonFormatter(logging.Formatter):
    def format(self, record):
        # Format UTC timestamp in ISO 8601 format with millisecond precision (RFC3339)
        created_dt = datetime.fromtimestamp(record.created, tz=timezone.utc)
        iso_timestamp = created_dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + "Z"

        log_record = {
            "timestamp": iso_timestamp,
            "level": record.levelname,
            "message": record.getMessage(),
        }
        if record.exc_info:
            log_record["exception"] = self.formatException(record.exc_info)
        
        # Include extra attributes passed to log statements via `extra={...}`
        standard_attrs = {
            'args', 'asctime', 'created', 'exc_info', 'exc_text', 'filename',
            'funcName', 'levelname', 'levelno', 'lineno', 'module',
            'msecs', 'message', 'msg', 'name', 'pathname', 'process',
            'processName', 'relativeCreated', 'stack_info', 'thread', 'threadName'
        }
        for key, val in record.__dict__.items():
            if key not in standard_attrs:
                log_record[key] = val
        return json.dumps(log_record)

logger = logging.getLogger("health-check")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JsonFormatter())
logger.addHandler(handler)

def log_check_results(check_type, results, last_error, default_api_base=None):
    """
    Log results:
    - Emits exactly one structured JSON ERROR log line for each failed endpoint.
    - Emits a concise structured JSON INFO log line summarizing the check results.
    - If execution failed before results could be generated, emits an ERROR log with the failure.
    """
    active_results = [r for r in results if not r.get("skipped", False)] if results else []
    failed_items = [r for r in active_results if not r.get("success", False)]
    
    if active_results:
        passed_count = len(active_results) - len(failed_items)
        for item in active_results:
            if item.get("success", False) and isinstance(item.get("attempted_models"), list):
                failed_attempts = [a for a in item["attempted_models"] if not a.get("success", False)]
                if failed_attempts:
                    step_name = item.get("step") or item.get("model_name") or item.get("model")
                    chosen = item.get("chosen_model")
                    logger.warning(
                        f"Health check {step_name} succeeded via fallback model {chosen} "
                        f"after {len(failed_attempts)} model(s) failed",
                        extra={
                            "type": check_type,
                            "model_name": step_name,
                            "chosen_model": chosen,
                            "attempted_models": item["attempted_models"],
                        },
                    )
        if failed_items:
            for item in failed_items:
                model_name = item.get("step") or item.get("model_name") or item.get("model")
                supplier = item.get("supplier")
                api_base = item.get("api_base") or default_api_base
                error = item.get("error")
                
                extra_payload = {
                    "type": check_type,
                    "model_name": model_name,
                    "error": error,
                }
                if supplier:
                    extra_payload["supplier"] = supplier
                if api_base:
                    extra_payload["api_base"] = api_base
                if isinstance(item.get("attempted_models"), list):
                    extra_payload["attempted_models"] = item["attempted_models"]
                    
                logger.error(
                    f"Health check endpoint failed for {model_name or check_type}",
                    extra=extra_payload
                )
            logger.info(
                f"{check_type} health check finished with failures ({passed_count}/{len(active_results)} passed)",
                extra={
                    "type": check_type,
                    "status": "failed",
                    "total": len(active_results),
                    "passed": passed_count,
                    "failed": len(failed_items)
                }
            )
        else:
            summary_extra = {
                "type": check_type,
                "status": "success",
                "total": len(active_results),
                "passed": passed_count,
                "failed": 0
            }
            for item in active_results:
                if item.get("chosen_model"):
                    summary_extra["chosen_model"] = item["chosen_model"]
                    break
            logger.info(
                f"{check_type} health check completed successfully ({passed_count}/{len(active_results)} passed)",
                extra=summary_extra
            )
    elif last_error:
        extra_payload = {
            "type": check_type,
            "error": last_error,
        }
        if default_api_base:
            extra_payload["api_base"] = default_api_base
            
        logger.error(
            f"Health check execution failed for {check_type}: {last_error}",
            extra=extra_payload
        )
    now_ts = time.time()
    max_ttft = max(
        [float(r.get("ttft") or 0.0) for r in (results or []) if isinstance(r.get("ttft"), (int, float))],
        default=0.05,
    )
    emit_otlp_check_trace(check_type, now_ts - max(max_ttft, 0.05), now_ts, results, last_error)


def _otlp_attr(key, val):
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    if isinstance(val, float):
        return {"key": key, "value": {"doubleValue": val}}
    return {"key": key, "value": {"stringValue": str(val)}}


def emit_otlp_check_trace(check_type, start_ts, end_ts, results, last_error):
    """
    Emit lightweight zero-dependency OTLP/HTTP trace spans to ClickStack when
    OTEL_EXPORTER_OTLP_HTTP_ENDPOINT is set. Never logs prompts or secrets.
    """
    otlp_http = (os.environ.get("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT") or "").strip().rstrip("/")
    if not otlp_http:
        return

    def _send():
        try:
            trace_id = secrets.token_hex(16)
            parent_span_id = secrets.token_hex(8)
            service_name = os.environ.get("OTEL_SERVICE_NAME", "health-check")
            start_ns = str(int(start_ts * 1e9))
            end_ns = str(int(max(end_ts, start_ts + 0.001) * 1e9))

            failed_count = sum(1 for r in (results or []) if not r.get("success", False))
            total_count = len(results or [])
            overall_ok = (last_error is None) and (failed_count == 0)

            parent_attrs = [
                _otlp_attr("check.layer", check_type),
                _otlp_attr("check.total", total_count),
                _otlp_attr("check.passed", total_count - failed_count),
                _otlp_attr("check.failed", failed_count),
            ]
            if last_error:
                parent_attrs.append(_otlp_attr("error.message", str(last_error)[:300]))

            spans = [
                {
                    "traceId": trace_id,
                    "spanId": parent_span_id,
                    "name": f"health_check.{check_type}",
                    "kind": 1,
                    "startTimeUnixNano": start_ns,
                    "endTimeUnixNano": end_ns,
                    "attributes": parent_attrs,
                    "status": {"code": 1 if overall_ok else 2, "message": "" if overall_ok else "probe_failed"},
                }
            ]

            for item in results or []:
                model_name = item.get("model_name") or item.get("model") or "unknown"
                ok = bool(item.get("success", False))
                ttft = item.get("ttft")
                child_end_ts = start_ts + (float(ttft) if isinstance(ttft, (int, float)) and ttft > 0 else 0.001)
                attrs = [
                    _otlp_attr("check.layer", check_type),
                    _otlp_attr("gen_ai.request.model", str(model_name)),
                    _otlp_attr("check.success", ok),
                ]
                if item.get("supplier"):
                    attrs.append(_otlp_attr("gen_ai.system", str(item["supplier"])))
                if item.get("chosen_model"):
                    attrs.append(_otlp_attr("gen_ai.response.model", str(item["chosen_model"])))
                if isinstance(item.get("attempted_models"), list):
                    attrs.append(_otlp_attr("check.attempted_models_count", len(item["attempted_models"])))
                if isinstance(ttft, (int, float)):
                    attrs.append(_otlp_attr("gen_ai.server.time_to_first_token", float(ttft)))
                if not ok and item.get("error"):
                    attrs.append(_otlp_attr("error.message", str(item["error"])[:300]))

                spans.append(
                    {
                        "traceId": trace_id,
                        "spanId": secrets.token_hex(8),
                        "parentSpanId": parent_span_id,
                        "name": f"probe {model_name}",
                        "kind": 3,
                        "startTimeUnixNano": start_ns,
                        "endTimeUnixNano": str(int(min(end_ts, child_end_ts) * 1e9)),
                        "attributes": attrs,
                        "status": {"code": 1 if ok else 2},
                    }
                )

            payload = {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [
                                _otlp_attr("service.name", service_name),
                            ]
                        },
                        "scopeSpans": [{"scope": {"name": "publicai.health-check"}, "spans": spans}],
                    }
                ]
            }
            req = urllib.request.Request(
                f"{otlp_http}/v1/traces",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3):
                pass
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()

# Global state
suppliers_results = []
suppliers_last_run_timestamp = 0.0
suppliers_last_error = None

publicai_results = []
publicai_last_run_timestamp = 0.0
publicai_last_error = None

zuplo_results = []
zuplo_last_run_timestamp = 0.0
zuplo_last_error = None

platform_e2e_results = []
platform_e2e_last_run_timestamp = 0.0
platform_e2e_last_error = None
platform_e2e_total_duration_seconds = None
platform_e2e_core_success = True
platform_e2e_cleanup_success = True
platform_e2e_chosen_model = None
platform_e2e_attempted_models = []

# Consecutive failure streak tracking per layer and model key
failure_streaks = {
    "suppliers": {},
    "publicai_router": {},
    "zuplo": {},
    "platform_e2e": {},
}

MINUTELY_INTERVAL_SECONDS = 300.0
HOURLY_INTERVAL_SECONDS = 3600.0
CHECK_TIMEOUT_SECONDS = int(os.environ.get("CHECK_TIMEOUT_SECONDS", 100))
PLATFORM_E2E_TIMEOUT_SECONDS = int(os.environ.get("PLATFORM_E2E_TIMEOUT_SECONDS", 480))
ZUPLO_5XX_MAX_RETRIES = int(os.environ.get("ZUPLO_5XX_MAX_RETRIES", 3))
ZUPLO_5XX_RETRY_DELAY_SECONDS = float(os.environ.get("ZUPLO_5XX_RETRY_DELAY_SECONDS", 300.0))
_HTTP_5XX_RE = re.compile(r"\bHTTP Error 5\d{2}\b", re.IGNORECASE)


def is_http_5xx_error(results, last_error):
    """Return True if a check failed with an HTTP 5xx error (check-level or per-model)."""
    if last_error and _HTTP_5XX_RE.search(str(last_error)):
        return True
    for item in results or []:
        if not item.get("success", False):
            err = item.get("error")
            if err and _HTTP_5XX_RE.search(str(err)):
                return True
    return False


def get_health_check_mode():
    mode = (os.environ.get("HEALTH_CHECK_MODE") or "all").strip().lower()
    return mode if mode in ("all", "prober", "e2e") else "all"


def is_platform_e2e_enabled():
    mode = get_health_check_mode()
    if mode == "prober":
        return False
    if mode == "e2e":
        return True
    return os.environ.get("PLATFORM_E2E_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def fetch_remote_platform_e2e_layer():
    """When running in prober mode, optionally fetch the platform_e2e layer from the isolated platform-e2e service."""
    remote_base = (os.environ.get("PLATFORM_E2E_URL") or "").strip().rstrip("/")
    if not remote_base:
        return None
    try:
        req = urllib.request.Request(f"{remote_base}/results", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
            layer = (payload.get("layers") or {}).get("platform_e2e")
            return layer if isinstance(layer, dict) else None
    except Exception as exc:
        logger.warning(f"Failed to fetch remote platform_e2e results from {remote_base}: {exc}")
        return None


def _ts_to_iso(ts):
    if not ts or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_failure_streaks(layer, results, run_ts):
    """Update consecutive failure counts and first-failure timestamps. Must be called under data_lock."""
    streaks = failure_streaks.setdefault(layer, {})
    seen_keys = set()
    for item in results:
        key = item.get("step") or item.get("model") or item.get("model_name") or ""
        if not key:
            continue
        seen_keys.add(key)
        if item.get("skipped", False):
            # Do not increment or reset streak when a downstream step was skipped due to an earlier step failing
            continue
        if item.get("success", False):
            streaks.pop(key, None)
        else:
            existing = streaks.get(key)
            if existing:
                existing["consecutive_failures"] += 1
            else:
                streaks[key] = {
                    "consecutive_failures": 1,
                    "failing_since": run_ts,
                }
    # Prune models no longer present in the latest results
    for stale_key in list(streaks.keys()):
        if stale_key not in seen_keys:
            streaks.pop(stale_key, None)


def format_layer_results(layer, results, last_run_ts, last_error, interval_seconds, extra_fields=None):
    """Build JSON-serializable layer payload without internal URLs/secrets. Must be called under data_lock."""
    streaks = failure_streaks.get(layer, {})
    formatted = []
    for item in results:
        key = item.get("step") or item.get("model") or item.get("model_name") or ""
        streak = streaks.get(key)
        skipped = bool(item.get("skipped", False))
        entry = {
            "model": item.get("model", key),
            "success": bool(item.get("success", False)),
            "ttft": item.get("ttft"),
            "error": item.get("error"),
            "consecutive_failures": 0 if skipped else (streak["consecutive_failures"] if streak else 0),
            "failing_since": None if skipped else (_ts_to_iso(streak["failing_since"]) if streak else None),
        }
        if "step" in item:
            entry["step"] = item.get("step")
            entry["skipped"] = skipped
            entry["duration_seconds"] = item.get("duration_seconds")
        if "model_name" in item:
            entry["model_name"] = item.get("model_name")
        if "supplier" in item:
            entry["supplier"] = item.get("supplier")
        if "chosen_model" in item:
            entry["chosen_model"] = item.get("chosen_model")
        if "attempted_models" in item:
            entry["attempted_models"] = item.get("attempted_models")
        formatted.append(entry)

    # Only report check_error when the check script itself failed to produce results
    check_error = last_error if (not results and last_error) else None
    payload = {
        "last_run_timestamp": last_run_ts,
        "last_run_at": _ts_to_iso(last_run_ts),
        "interval_seconds": int(interval_seconds),
        "check_error": check_error,
        "results": formatted,
    }
    if extra_fields:
        payload.update(extra_fields)
    return payload

def run_suppliers_check():
    global suppliers_results, suppliers_last_run_timestamp, suppliers_last_error
    suppliers_script = "/app/suppliers.py"
    if not os.path.exists(suppliers_script):
        suppliers_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "suppliers.py"))
        
    try:
        result = subprocess.run(
            [sys.executable, suppliers_script, "-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS
        )
        try:
            data = json.loads(result.stdout)
            with data_lock:
                suppliers_results = data.get("results", [])
                suppliers_last_run_timestamp = time.time()
                update_failure_streaks("suppliers", suppliers_results, suppliers_last_run_timestamp)
                error_obj = data.get("error")
                if error_obj:
                    suppliers_last_error = error_obj.get("message")
                else:
                    suppliers_last_error = None
            log_check_results("supplier", suppliers_results, suppliers_last_error)
        except json.JSONDecodeError:
            with data_lock:
                suppliers_results = []
                suppliers_last_run_timestamp = time.time()
                suppliers_last_error = f"Invalid JSON output from suppliers.py. Stdout: {result.stdout[:500]} Stderr: {result.stderr[:500]}"
            log_check_results("supplier", [], suppliers_last_error)
    except subprocess.TimeoutExpired:
        with data_lock:
            suppliers_results = []
            suppliers_last_run_timestamp = time.time()
            suppliers_last_error = f"Suppliers health check timed out after {CHECK_TIMEOUT_SECONDS}s"
        log_check_results("supplier", [], suppliers_last_error)
    except Exception as e:
        with data_lock:
            suppliers_results = []
            suppliers_last_run_timestamp = time.time()
            suppliers_last_error = f"Exception running suppliers.py: {e}"
        log_check_results("supplier", [], suppliers_last_error)

def run_publicai_router_check():
    global publicai_results, publicai_last_run_timestamp, publicai_last_error
    litellm_script = "/app/litellm.py"
    if not os.path.exists(litellm_script):
        litellm_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "litellm.py"))
    
    default_url = os.environ.get("PUBLICAI_ROUTER_URL") or "https://api-internal.publicai.co"
    try:
        result = subprocess.run(
            [sys.executable, litellm_script, "--router-name", "publicai_router", "-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS
        )
        try:
            data = json.loads(result.stdout)
            with data_lock:
                publicai_results = data.get("results", [])
                publicai_last_run_timestamp = time.time()
                update_failure_streaks("publicai_router", publicai_results, publicai_last_run_timestamp)
                error_obj = data.get("error")
                if error_obj:
                    publicai_last_error = error_obj.get("message")
                else:
                    publicai_last_error = None
            log_check_results("publicai-router", publicai_results, publicai_last_error, default_api_base=default_url)
        except json.JSONDecodeError:
            with data_lock:
                publicai_results = []
                publicai_last_run_timestamp = time.time()
                publicai_last_error = f"Invalid JSON output from litellm.py (publicai_router). Stdout: {result.stdout[:500]} Stderr: {result.stderr[:500]}"
            log_check_results("publicai-router", [], publicai_last_error, default_api_base=default_url)
    except subprocess.TimeoutExpired:
        with data_lock:
            publicai_results = []
            publicai_last_run_timestamp = time.time()
            publicai_last_error = f"PublicAI Router health check timed out after {CHECK_TIMEOUT_SECONDS}s"
        log_check_results("publicai-router", [], publicai_last_error, default_api_base=default_url)
    except Exception as e:
        with data_lock:
            publicai_results = []
            publicai_last_run_timestamp = time.time()
            publicai_last_error = f"Exception running litellm.py (publicai_router): {e}"
        log_check_results("publicai-router", [], publicai_last_error, default_api_base=default_url)

def _run_zuplo_check_once():
    global zuplo_results, zuplo_last_run_timestamp, zuplo_last_error
    zuplo_script = "/app/zuplo.py"
    if not os.path.exists(zuplo_script):
        zuplo_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "zuplo.py"))
        
    try:
        result = subprocess.run(
            [sys.executable, zuplo_script, "-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS
        )
        try:
            data = json.loads(result.stdout)
            current_results = data.get("results", [])
            error_obj = data.get("error")
            current_error = error_obj.get("message") if error_obj else None
            with data_lock:
                zuplo_results = current_results
                zuplo_last_run_timestamp = time.time()
                update_failure_streaks("zuplo", zuplo_results, zuplo_last_run_timestamp)
                zuplo_last_error = current_error
            log_check_results("zuplo", current_results, current_error, default_api_base="https://api.publicai.co")
            return current_results, current_error
        except json.JSONDecodeError:
            current_error = f"Invalid JSON output from zuplo.py. Stdout: {result.stdout[:500]} Stderr: {result.stderr[:500]}"
            with data_lock:
                zuplo_results = []
                zuplo_last_run_timestamp = time.time()
                zuplo_last_error = current_error
            log_check_results("zuplo", [], current_error, default_api_base="https://api.publicai.co")
            return [], current_error
    except subprocess.TimeoutExpired:
        current_error = f"Zuplo health check timed out after {CHECK_TIMEOUT_SECONDS}s"
        with data_lock:
            zuplo_results = []
            zuplo_last_run_timestamp = time.time()
            zuplo_last_error = current_error
        log_check_results("zuplo", [], current_error, default_api_base="https://api.publicai.co")
        return [], current_error
    except Exception as e:
        current_error = f"Exception running zuplo.py: {e}"
        with data_lock:
            zuplo_results = []
            zuplo_last_run_timestamp = time.time()
            zuplo_last_error = current_error
        log_check_results("zuplo", [], current_error, default_api_base="https://api.publicai.co")
        return [], current_error


def run_zuplo_check(max_retries=None, retry_delay_seconds=None, sleep_fn=time.sleep):
    if max_retries is None:
        max_retries = max(0, ZUPLO_5XX_MAX_RETRIES)
    if retry_delay_seconds is None:
        retry_delay_seconds = max(0.0, ZUPLO_5XX_RETRY_DELAY_SECONDS)

    results, last_error = _run_zuplo_check_once()
    for attempt in range(1, max_retries + 1):
        if not is_http_5xx_error(results, last_error):
            break
        logger.warning(
            f"Zuplo health check hit HTTP 5xx error; retrying in {int(retry_delay_seconds)}s "
            f"(retry {attempt}/{max_retries})...",
            extra={
                "type": "zuplo",
                "retry_attempt": attempt,
                "max_retries": max_retries,
                "retry_delay_seconds": retry_delay_seconds,
                "error": last_error,
            },
        )
        sleep_fn(retry_delay_seconds)
        results, last_error = _run_zuplo_check_once()

def run_platform_e2e_check():
    global platform_e2e_results, platform_e2e_last_run_timestamp, platform_e2e_last_error
    global platform_e2e_total_duration_seconds, platform_e2e_core_success, platform_e2e_cleanup_success
    global platform_e2e_chosen_model, platform_e2e_attempted_models

    e2e_script = "/app/platform_e2e.py"
    if not os.path.exists(e2e_script):
        e2e_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "platform_e2e.py"))

    default_url = os.environ.get("PLATFORM_E2E_BASE_URL") or "https://platform.publicai.co"
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, e2e_script, "-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        stdout_data, stderr_data = proc.communicate(timeout=PLATFORM_E2E_TIMEOUT_SECONDS)
        try:
            data = json.loads(stdout_data)
            with data_lock:
                platform_e2e_results = data.get("results", [])
                platform_e2e_last_run_timestamp = time.time()
                platform_e2e_total_duration_seconds = data.get("total_duration_seconds")
                platform_e2e_core_success = bool(data.get("core_success", data.get("success", False)))
                platform_e2e_cleanup_success = bool(data.get("cleanup_success", True))
                platform_e2e_chosen_model = data.get("chosen_model")
                raw_attempts = data.get("attempted_models")
                platform_e2e_attempted_models = raw_attempts if isinstance(raw_attempts, list) else []
                update_failure_streaks("platform_e2e", platform_e2e_results, platform_e2e_last_run_timestamp)
                error_obj = data.get("error")
                if error_obj:
                    platform_e2e_last_error = error_obj.get("message")
                else:
                    platform_e2e_last_error = None
            log_check_results("platform-e2e", platform_e2e_results, platform_e2e_last_error, default_api_base=default_url)
        except json.JSONDecodeError:
            with data_lock:
                platform_e2e_results = []
                platform_e2e_last_run_timestamp = time.time()
                platform_e2e_total_duration_seconds = None
                platform_e2e_core_success = False
                platform_e2e_cleanup_success = False
                platform_e2e_chosen_model = None
                platform_e2e_attempted_models = []
                platform_e2e_last_error = (
                    f"Invalid JSON output from platform_e2e.py. "
                    f"Stdout: {stdout_data[:400]} Stderr: {stderr_data[:400]}"
                )
            log_check_results("platform-e2e", [], platform_e2e_last_error, default_api_base=default_url)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            proc.communicate()
        with data_lock:
            platform_e2e_results = []
            platform_e2e_last_run_timestamp = time.time()
            platform_e2e_total_duration_seconds = float(PLATFORM_E2E_TIMEOUT_SECONDS)
            platform_e2e_core_success = False
            platform_e2e_cleanup_success = False
            platform_e2e_chosen_model = None
            platform_e2e_attempted_models = []
            platform_e2e_last_error = f"Platform E2E health check timed out after {PLATFORM_E2E_TIMEOUT_SECONDS}s"
        log_check_results("platform-e2e", [], platform_e2e_last_error, default_api_base=default_url)
    except Exception as e:
        with data_lock:
            platform_e2e_results = []
            platform_e2e_last_run_timestamp = time.time()
            platform_e2e_total_duration_seconds = None
            platform_e2e_core_success = False
            platform_e2e_cleanup_success = False
            platform_e2e_chosen_model = None
            platform_e2e_attempted_models = []
            platform_e2e_last_error = f"Exception running platform_e2e.py: {e}"
        log_check_results("platform-e2e", [], platform_e2e_last_error, default_api_base=default_url)


def minutely_scheduler_loop():
    interval = MINUTELY_INTERVAL_SECONDS
    while True:
        start_time = time.time()
        try:
            logger.info("Starting 5-minute health checks (Suppliers, PublicAI Router)...", extra={"type": "scheduler"})
            t_sup = threading.Thread(target=run_suppliers_check)
            t_pub = threading.Thread(target=run_publicai_router_check)
            t_sup.start()
            t_pub.start()
            t_sup.join()
            t_pub.join()
        except Exception as e:
            logger.error(f"Error in minutely_scheduler_loop: {e}", exc_info=True, extra={"type": "scheduler"})
        elapsed = time.time() - start_time
        sleep_time = max(0.0, interval - elapsed)
        time.sleep(sleep_time)

def hourly_scheduler_loop():
    interval = HOURLY_INTERVAL_SECONDS
    while True:
        start_time = time.time()
        try:
            mode = get_health_check_mode()
            e2e_enabled = is_platform_e2e_enabled()
            threads = []
            labels = []
            if mode in ("all", "prober"):
                threads.append(threading.Thread(target=run_zuplo_check))
                labels.append("Zuplo")
            if e2e_enabled:
                threads.append(threading.Thread(target=run_platform_e2e_check))
                labels.append("Platform E2E")
            if threads:
                logger.info(
                    f"Starting hourly health checks ({', '.join(labels)})...",
                    extra={"type": "scheduler"},
                )
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
        except Exception as e:
            logger.error(f"Error in hourly_scheduler_loop: {e}", exc_info=True, extra={"type": "scheduler"})
        elapsed = time.time() - start_time
        sleep_time = max(0.0, interval - elapsed)
        time.sleep(sleep_time)

class MetricsHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Silent HTTP request logging to avoid cluttering stdout with health/metric scrapes
        pass

    def do_GET(self):
        if self.path == "/metrics":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.end_headers()

            lines = []
            mode = get_health_check_mode()
            with data_lock:
                if mode in ("all", "prober"):
                    # --- Suppliers Metrics ---
                    lines.append("# HELP suppliers_last_run_timestamp_seconds Unix timestamp of the last health check run")
                    lines.append("# TYPE suppliers_last_run_timestamp_seconds gauge")
                    lines.append(f"suppliers_last_run_timestamp_seconds {suppliers_last_run_timestamp}")

                    suppliers_global_success = 1 if suppliers_last_error is None else 0
                    lines.append("# HELP suppliers_test_global_success Overall status of the health checks (1 = success, 0 = failure)")
                    lines.append("# TYPE suppliers_test_global_success gauge")
                    lines.append(f"suppliers_test_global_success {suppliers_global_success}")

                    lines.append("# HELP suppliers_model_test_success Success status of individual model test (1 = success, 0 = failure)")
                    lines.append("# TYPE suppliers_model_test_success gauge")
                    for r in suppliers_results:
                        model = r.get("model", "")
                        success_val = 1 if r.get("success", False) else 0
                        lines.append(f'suppliers_model_test_success{{model="{model}"}} {success_val}')

                    lines.append("# HELP suppliers_model_ttft_seconds Time to First Token (TTFT) in seconds for model")
                    lines.append("# TYPE suppliers_model_ttft_seconds gauge")
                    for r in suppliers_results:
                        model = r.get("model", "")
                        ttft = r.get("ttft")
                        if ttft is not None:
                            lines.append(f'suppliers_model_ttft_seconds{{model="{model}"}} {ttft}')
                        else:
                            lines.append(f'suppliers_model_ttft_seconds{{model="{model}"}} NaN')

                    # --- PublicAI Router (LiteLLM) Metrics ---
                    lines.append("# HELP publicai_router_last_run_timestamp_seconds Unix timestamp of the last health check run")
                    lines.append("# TYPE publicai_router_last_run_timestamp_seconds gauge")
                    lines.append(f"publicai_router_last_run_timestamp_seconds {publicai_last_run_timestamp}")

                    publicai_global_success = 1 if publicai_last_error is None else 0
                    lines.append("# HELP publicai_router_test_global_success Overall status of the health checks (1 = success, 0 = failure)")
                    lines.append("# TYPE publicai_router_test_global_success gauge")
                    lines.append(f"publicai_router_test_global_success {publicai_global_success}")

                    lines.append("# HELP publicai_router_model_test_success Success status of individual model test (1 = success, 0 = failure)")
                    lines.append("# TYPE publicai_router_model_test_success gauge")
                    for r in publicai_results:
                        model = r.get("model", "")
                        success_val = 1 if r.get("success", False) else 0
                        lines.append(f'publicai_router_model_test_success{{model="{model}"}} {success_val}')

                    lines.append("# HELP publicai_router_model_ttft_seconds Time to First Token (TTFT) in seconds for model")
                    lines.append("# TYPE publicai_router_model_ttft_seconds gauge")
                    for r in publicai_results:
                        model = r.get("model", "")
                        ttft = r.get("ttft")
                        if ttft is not None:
                            lines.append(f'publicai_router_model_ttft_seconds{{model="{model}"}} {ttft}')
                        else:
                            lines.append(f'publicai_router_model_ttft_seconds{{model="{model}"}} NaN')

                    # --- Zuplo Metrics ---
                    lines.append("# HELP zuplo_last_run_timestamp_seconds Unix timestamp of the last health check run")
                    lines.append("# TYPE zuplo_last_run_timestamp_seconds gauge")
                    lines.append(f"zuplo_last_run_timestamp_seconds {zuplo_last_run_timestamp}")

                    zuplo_global_success = 1 if zuplo_last_error is None else 0
                    lines.append("# HELP zuplo_test_global_success Overall status of the health checks (1 = success, 0 = failure)")
                    lines.append("# TYPE zuplo_test_global_success gauge")
                    lines.append(f"zuplo_test_global_success {zuplo_global_success}")

                    lines.append("# HELP zuplo_model_test_success Success status of individual model test (1 = success, 0 = failure)")
                    lines.append("# TYPE zuplo_model_test_success gauge")
                    for r in zuplo_results:
                        model = r.get("model", "")
                        success_val = 1 if r.get("success", False) else 0
                        lines.append(f'zuplo_model_test_success{{model="{model}"}} {success_val}')

                    lines.append("# HELP zuplo_model_ttft_seconds Time to First Token (TTFT) in seconds for model")
                    lines.append("# TYPE zuplo_model_ttft_seconds gauge")
                    for r in zuplo_results:
                        model = r.get("model", "")
                        ttft = r.get("ttft")
                        if ttft is not None:
                            lines.append(f'zuplo_model_ttft_seconds{{model="{model}"}} {ttft}')
                        else:
                            lines.append(f'zuplo_model_ttft_seconds{{model="{model}"}} NaN')

                # --- Platform E2E Synthetic Metrics (when enabled) ---
                if is_platform_e2e_enabled() or platform_e2e_last_run_timestamp > 0:
                    lines.append("# HELP platform_e2e_last_run_timestamp_seconds Unix timestamp of the last Platform E2E check run")
                    lines.append("# TYPE platform_e2e_last_run_timestamp_seconds gauge")
                    lines.append(f"platform_e2e_last_run_timestamp_seconds {platform_e2e_last_run_timestamp}")

                    e2e_global_ok = (
                        1
                        if (
                            platform_e2e_last_run_timestamp > 0
                            and platform_e2e_last_error is None
                            and platform_e2e_core_success
                            and platform_e2e_cleanup_success
                        )
                        else 0
                    )
                    lines.append("# HELP platform_e2e_test_global_success Overall status of the Platform E2E synthetic check (1 = success, 0 = failure)")
                    lines.append("# TYPE platform_e2e_test_global_success gauge")
                    lines.append(f"platform_e2e_test_global_success {e2e_global_ok}")

                    e2e_core_val = 1 if (platform_e2e_last_run_timestamp > 0 and platform_e2e_core_success and (platform_e2e_results or platform_e2e_last_error is None)) else 0
                    lines.append("# HELP platform_e2e_core_success Status of core new-user signup/wallet/API journey (1 = success, 0 = failure)")
                    lines.append("# TYPE platform_e2e_core_success gauge")
                    lines.append(f"platform_e2e_core_success {e2e_core_val}")

                    e2e_cleanup_val = 1 if (platform_e2e_last_run_timestamp > 0 and platform_e2e_cleanup_success) else 0
                    lines.append("# HELP platform_e2e_cleanup_success Status of synthetic test user cleanup across Lago/Zuplo (1 = success, 0 = failure)")
                    lines.append("# TYPE platform_e2e_cleanup_success gauge")
                    lines.append(f"platform_e2e_cleanup_success {e2e_cleanup_val}")

                    lines.append("# HELP platform_e2e_total_duration_seconds Total wall-clock duration of the Platform E2E check in seconds")
                    lines.append("# TYPE platform_e2e_total_duration_seconds gauge")
                    if platform_e2e_total_duration_seconds is not None:
                        lines.append(f"platform_e2e_total_duration_seconds {platform_e2e_total_duration_seconds}")
                    else:
                        lines.append("platform_e2e_total_duration_seconds NaN")

                    lines.append("# HELP platform_e2e_step_success Success status of individual Platform E2E step (1 = success, 0 = failure)")
                    lines.append("# TYPE platform_e2e_step_success gauge")
                    for r in platform_e2e_results:
                        if r.get("skipped", False):
                            continue
                        step_name = r.get("step") or r.get("model", "")
                        success_val = 1 if r.get("success", False) else 0
                        lines.append(f'platform_e2e_step_success{{step="{step_name}"}} {success_val}')

                    lines.append("# HELP platform_e2e_step_duration_seconds Duration in seconds of individual Platform E2E step")
                    lines.append("# TYPE platform_e2e_step_duration_seconds gauge")
                    for r in platform_e2e_results:
                        if r.get("skipped", False):
                            continue
                        step_name = r.get("step") or r.get("model", "")
                        dur = r.get("duration_seconds")
                        if dur is None:
                            dur = r.get("ttft")
                        if dur is not None:
                            lines.append(f'platform_e2e_step_duration_seconds{{step="{step_name}"}} {dur}')
                        else:
                            lines.append(f'platform_e2e_step_duration_seconds{{step="{step_name}"}} NaN')

            self.wfile.write(("\n".join(lines) + "\n").encode("utf-8"))

        elif self.path == "/results":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            now_ts = time.time()
            mode = get_health_check_mode()
            remote_e2e_layer = fetch_remote_platform_e2e_layer() if mode == "prober" else None
            with data_lock:
                layers_payload = {}
                if mode in ("all", "prober"):
                    layers_payload["suppliers"] = format_layer_results(
                        "suppliers",
                        suppliers_results,
                        suppliers_last_run_timestamp,
                        suppliers_last_error,
                        MINUTELY_INTERVAL_SECONDS,
                    )
                    layers_payload["publicai_router"] = format_layer_results(
                        "publicai_router",
                        publicai_results,
                        publicai_last_run_timestamp,
                        publicai_last_error,
                        MINUTELY_INTERVAL_SECONDS,
                    )
                    layers_payload["zuplo"] = format_layer_results(
                        "zuplo",
                        zuplo_results,
                        zuplo_last_run_timestamp,
                        zuplo_last_error,
                        HOURLY_INTERVAL_SECONDS,
                    )
                if is_platform_e2e_enabled() or platform_e2e_last_run_timestamp > 0:
                    layers_payload["platform_e2e"] = format_layer_results(
                        "platform_e2e",
                        platform_e2e_results,
                        platform_e2e_last_run_timestamp,
                        platform_e2e_last_error,
                        HOURLY_INTERVAL_SECONDS,
                        extra_fields={
                            "total_duration_seconds": platform_e2e_total_duration_seconds,
                            "core_success": platform_e2e_core_success,
                            "cleanup_success": platform_e2e_cleanup_success,
                            "chosen_model": platform_e2e_chosen_model,
                            "attempted_models": platform_e2e_attempted_models,
                        },
                    )
                elif remote_e2e_layer is not None:
                    layers_payload["platform_e2e"] = remote_e2e_layer
                payload = {
                    "generated_at": _ts_to_iso(now_ts),
                    "layers": layers_payload,
                }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        elif self.path in ("/healthz", "/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            with data_lock:
                e2e_active = is_platform_e2e_enabled() or platform_e2e_last_run_timestamp > 0
                all_ts = [
                    suppliers_last_run_timestamp,
                    publicai_last_run_timestamp,
                    zuplo_last_run_timestamp,
                ]
                if e2e_active:
                    all_ts.append(platform_e2e_last_run_timestamp)
                combined_err = (
                    suppliers_last_error
                    or publicai_last_error
                    or zuplo_last_error
                    or (platform_e2e_last_error if e2e_active else None)
                )
                status = {
                    "last_run_timestamp": max(all_ts),
                    "last_error": combined_err,
                    "success": combined_err is None,
                    "suppliers": {
                        "last_run_timestamp": suppliers_last_run_timestamp,
                        "last_error": suppliers_last_error,
                        "success": suppliers_last_error is None
                    },
                    "publicai_router": {
                        "last_run_timestamp": publicai_last_run_timestamp,
                        "last_error": publicai_last_error,
                        "success": publicai_last_error is None
                    },
                    "zuplo": {
                        "last_run_timestamp": zuplo_last_run_timestamp,
                        "last_error": zuplo_last_error,
                        "success": zuplo_last_error is None
                    }
                }
                if e2e_active:
                    status["platform_e2e"] = {
                        "last_run_timestamp": platform_e2e_last_run_timestamp,
                        "last_error": platform_e2e_last_error,
                        "total_duration_seconds": platform_e2e_total_duration_seconds,
                        "core_success": platform_e2e_core_success,
                        "cleanup_success": platform_e2e_cleanup_success,
                        "chosen_model": platform_e2e_chosen_model,
                        "attempted_models": platform_e2e_attempted_models,
                        "success": platform_e2e_last_error is None,
                    }
            self.wfile.write(json.dumps(status, indent=2).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")

def main():
    mode = get_health_check_mode()
    logger.info(f"Starting health-check runner in mode={mode}...", extra={"type": "startup", "mode": mode})

    if mode in ("all", "prober"):
        t_min = threading.Thread(target=minutely_scheduler_loop, daemon=True)
        t_min.start()

    t_hour = threading.Thread(target=hourly_scheduler_loop, daemon=True)
    t_hour.start()

    port = int(os.environ.get("PORT", 8000))
    server_address = ("", port)
    httpd = HTTPServer(server_address, MetricsHandler)
    logger.info(f"Starting server on port {port}...")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    logger.info("Server stopped.")

if __name__ == "__main__":
    main()
