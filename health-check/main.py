import os
import sys
import json
import time
from datetime import datetime, timezone
import subprocess
import threading
import logging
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
    failed_items = [r for r in results if not r.get("success", False)] if results else []
    
    if results:
        passed_count = len(results) - len(failed_items)
        if failed_items:
            for item in failed_items:
                model_name = item.get("model_name") or item.get("model")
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
                    
                logger.error(
                    f"Health check endpoint failed for {model_name or check_type}",
                    extra=extra_payload
                )
            logger.info(
                f"{check_type} health check finished with failures ({passed_count}/{len(results)} passed)",
                extra={
                    "type": check_type,
                    "status": "failed",
                    "total": len(results),
                    "passed": passed_count,
                    "failed": len(failed_items)
                }
            )
        else:
            logger.info(
                f"{check_type} health check completed successfully ({passed_count}/{len(results)} passed)",
                extra={
                    "type": check_type,
                    "status": "success",
                    "total": len(results),
                    "passed": passed_count,
                    "failed": 0
                }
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

# Global state
suppliers_results = []
suppliers_last_run_timestamp = 0.0
suppliers_last_error = None

publicai_results = []
publicai_last_run_timestamp = 0.0
publicai_last_error = None

currentai_results = []
currentai_last_run_timestamp = 0.0
currentai_last_error = None

zuplo_results = []
zuplo_last_run_timestamp = 0.0
zuplo_last_error = None

# Consecutive failure streak tracking per layer and model key
failure_streaks = {
    "suppliers": {},
    "publicai_router": {},
    "currentai_router": {},
    "zuplo": {},
}

MINUTELY_INTERVAL_SECONDS = 300.0
HOURLY_INTERVAL_SECONDS = 3600.0
CHECK_TIMEOUT_SECONDS = int(os.environ.get("CHECK_TIMEOUT_SECONDS", 100))


def _ts_to_iso(ts):
    if not ts or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_failure_streaks(layer, results, run_ts):
    """Update consecutive failure counts and first-failure timestamps. Must be called under data_lock."""
    streaks = failure_streaks.setdefault(layer, {})
    seen_keys = set()
    for item in results:
        key = item.get("model") or item.get("model_name") or ""
        if not key:
            continue
        seen_keys.add(key)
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


def format_layer_results(layer, results, last_run_ts, last_error, interval_seconds):
    """Build JSON-serializable layer payload without internal URLs/secrets. Must be called under data_lock."""
    streaks = failure_streaks.get(layer, {})
    formatted = []
    for item in results:
        key = item.get("model") or item.get("model_name") or ""
        streak = streaks.get(key)
        entry = {
            "model": item.get("model", ""),
            "success": bool(item.get("success", False)),
            "ttft": item.get("ttft"),
            "error": item.get("error"),
            "consecutive_failures": streak["consecutive_failures"] if streak else 0,
            "failing_since": _ts_to_iso(streak["failing_since"]) if streak else None,
        }
        if "model_name" in item:
            entry["model_name"] = item.get("model_name")
        if "supplier" in item:
            entry["supplier"] = item.get("supplier")
        formatted.append(entry)

    # Only report check_error when the check script itself failed to produce results
    check_error = last_error if (not results and last_error) else None
    return {
        "last_run_timestamp": last_run_ts,
        "last_run_at": _ts_to_iso(last_run_ts),
        "interval_seconds": int(interval_seconds),
        "check_error": check_error,
        "results": formatted,
    }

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

def run_currentai_router_check():
    global currentai_results, currentai_last_run_timestamp, currentai_last_error
    litellm_script = "/app/litellm.py"
    if not os.path.exists(litellm_script):
        litellm_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "litellm.py"))
    
    default_url = os.environ.get("CURRENTAI_ROUTER_URL") or "https://router.stg.aipotluck.org"
    try:
        result = subprocess.run(
            [sys.executable, litellm_script, "--router-name", "currentai_router", "-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS
        )
        try:
            data = json.loads(result.stdout)
            with data_lock:
                currentai_results = data.get("results", [])
                currentai_last_run_timestamp = time.time()
                update_failure_streaks("currentai_router", currentai_results, currentai_last_run_timestamp)
                error_obj = data.get("error")
                if error_obj:
                    currentai_last_error = error_obj.get("message")
                else:
                    currentai_last_error = None
            log_check_results("currentai-router", currentai_results, currentai_last_error, default_api_base=default_url)
        except json.JSONDecodeError:
            with data_lock:
                currentai_results = []
                currentai_last_run_timestamp = time.time()
                currentai_last_error = f"Invalid JSON output from litellm.py (currentai_router). Stdout: {result.stdout[:500]} Stderr: {result.stderr[:500]}"
            log_check_results("currentai-router", [], currentai_last_error, default_api_base=default_url)
    except subprocess.TimeoutExpired:
        with data_lock:
            currentai_results = []
            currentai_last_run_timestamp = time.time()
            currentai_last_error = f"CurrentAI Router health check timed out after {CHECK_TIMEOUT_SECONDS}s"
        log_check_results("currentai-router", [], currentai_last_error, default_api_base=default_url)
    except Exception as e:
        with data_lock:
            currentai_results = []
            currentai_last_run_timestamp = time.time()
            currentai_last_error = f"Exception running litellm.py (currentai_router): {e}"
        log_check_results("currentai-router", [], currentai_last_error, default_api_base=default_url)

def run_zuplo_check():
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
            with data_lock:
                zuplo_results = data.get("results", [])
                zuplo_last_run_timestamp = time.time()
                update_failure_streaks("zuplo", zuplo_results, zuplo_last_run_timestamp)
                error_obj = data.get("error")
                if error_obj:
                    zuplo_last_error = error_obj.get("message")
                else:
                    zuplo_last_error = None
            log_check_results("zuplo", zuplo_results, zuplo_last_error, default_api_base="https://api.publicai.co")
        except json.JSONDecodeError:
            with data_lock:
                zuplo_results = []
                zuplo_last_run_timestamp = time.time()
                zuplo_last_error = f"Invalid JSON output from zuplo.py. Stdout: {result.stdout[:500]} Stderr: {result.stderr[:500]}"
            log_check_results("zuplo", [], zuplo_last_error, default_api_base="https://api.publicai.co")
    except subprocess.TimeoutExpired:
        with data_lock:
            zuplo_results = []
            zuplo_last_run_timestamp = time.time()
            zuplo_last_error = f"Zuplo health check timed out after {CHECK_TIMEOUT_SECONDS}s"
        log_check_results("zuplo", [], zuplo_last_error, default_api_base="https://api.publicai.co")
    except Exception as e:
        with data_lock:
            zuplo_results = []
            zuplo_last_run_timestamp = time.time()
            zuplo_last_error = f"Exception running zuplo.py: {e}"
        log_check_results("zuplo", [], zuplo_last_error, default_api_base="https://api.publicai.co")

def minutely_scheduler_loop():
    interval = MINUTELY_INTERVAL_SECONDS
    while True:
        start_time = time.time()
        try:
            logger.info("Starting 5-minute health checks (Suppliers, PublicAI Router, CurrentAI Router)...", extra={"type": "scheduler"})
            t_sup = threading.Thread(target=run_suppliers_check)
            t_pub = threading.Thread(target=run_publicai_router_check)
            t_cur = threading.Thread(target=run_currentai_router_check)
            t_sup.start()
            t_pub.start()
            t_cur.start()
            t_sup.join()
            t_pub.join()
            t_cur.join()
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
            logger.info("Starting hourly health checks (Zuplo)...", extra={"type": "scheduler"})
            t_zup = threading.Thread(target=run_zuplo_check)
            t_zup.start()
            t_zup.join()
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
            with data_lock:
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

                # --- CurrentAI Router (LiteLLM) Metrics ---
                lines.append("# HELP currentai_router_last_run_timestamp_seconds Unix timestamp of the last health check run")
                lines.append("# TYPE currentai_router_last_run_timestamp_seconds gauge")
                lines.append(f"currentai_router_last_run_timestamp_seconds {currentai_last_run_timestamp}")

                currentai_global_success = 1 if currentai_last_error is None else 0
                lines.append("# HELP currentai_router_test_global_success Overall status of the health checks (1 = success, 0 = failure)")
                lines.append("# TYPE currentai_router_test_global_success gauge")
                lines.append(f"currentai_router_test_global_success {currentai_global_success}")

                lines.append("# HELP currentai_router_model_test_success Success status of individual model test (1 = success, 0 = failure)")
                lines.append("# TYPE currentai_router_model_test_success gauge")
                for r in currentai_results:
                    model = r.get("model", "")
                    success_val = 1 if r.get("success", False) else 0
                    lines.append(f'currentai_router_model_test_success{{model="{model}"}} {success_val}')

                lines.append("# HELP currentai_router_model_ttft_seconds Time to First Token (TTFT) in seconds for model")
                lines.append("# TYPE currentai_router_model_ttft_seconds gauge")
                for r in currentai_results:
                    model = r.get("model", "")
                    ttft = r.get("ttft")
                    if ttft is not None:
                        lines.append(f'currentai_router_model_ttft_seconds{{model="{model}"}} {ttft}')
                    else:
                        lines.append(f'currentai_router_model_ttft_seconds{{model="{model}"}} NaN')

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

            self.wfile.write(("\n".join(lines) + "\n").encode("utf-8"))

        elif self.path == "/results":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            now_ts = time.time()
            with data_lock:
                payload = {
                    "generated_at": _ts_to_iso(now_ts),
                    "layers": {
                        "suppliers": format_layer_results(
                            "suppliers",
                            suppliers_results,
                            suppliers_last_run_timestamp,
                            suppliers_last_error,
                            MINUTELY_INTERVAL_SECONDS,
                        ),
                        "publicai_router": format_layer_results(
                            "publicai_router",
                            publicai_results,
                            publicai_last_run_timestamp,
                            publicai_last_error,
                            MINUTELY_INTERVAL_SECONDS,
                        ),
                        "zuplo": format_layer_results(
                            "zuplo",
                            zuplo_results,
                            zuplo_last_run_timestamp,
                            zuplo_last_error,
                            HOURLY_INTERVAL_SECONDS,
                        ),
                    },
                }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        elif self.path in ("/healthz", "/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            with data_lock:
                status = {
                    "last_run_timestamp": max(suppliers_last_run_timestamp, publicai_last_run_timestamp, currentai_last_run_timestamp, zuplo_last_run_timestamp),
                    "last_error": suppliers_last_error or publicai_last_error or currentai_last_error or zuplo_last_error,
                    "success": suppliers_last_error is None and publicai_last_error is None and currentai_last_error is None and zuplo_last_error is None,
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
                    "currentai_router": {
                        "last_run_timestamp": currentai_last_run_timestamp,
                        "last_error": currentai_last_error,
                        "success": currentai_last_error is None
                    },
                    "zuplo": {
                        "last_run_timestamp": zuplo_last_run_timestamp,
                        "last_error": zuplo_last_error,
                        "success": zuplo_last_error is None
                    }
                }
            self.wfile.write(json.dumps(status, indent=2).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")

def main():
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
