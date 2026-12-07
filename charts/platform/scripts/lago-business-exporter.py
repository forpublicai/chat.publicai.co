#!/usr/bin/env python3
"""
Read-only Lago Business & Product KPI Exporter for Prometheus & OpenTelemetry (ClickStack).
Queries Lago PostgreSQL using strictly READ ONLY transactions every POLL_INTERVAL_SECONDS
and exposes low-cardinality business gauges (no customer/org PII or high-cardinality IDs).
"""

import json
import os
import secrets
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest

POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "60"))
PORT = int(os.environ.get("PORT", "8000"))
SERVICE_NAME = os.environ.get("OTEL_SERVICE_NAME", "lago-business-exporter")
OTLP_HTTP = (os.environ.get("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT") or "").strip().rstrip("/")

SUBSCRIPTION_STATUS = {
    0: "pending",
    1: "active",
    2: "terminated",
    3: "canceled",
    4: "incomplete",
}
WALLET_STATUS = {0: "active", 1: "terminated"}
WT_STATUS = {0: "pending", 1: "settled", 2: "failed"}
WT_TX_STATUS = {0: "purchased", 1: "granted", 2: "voided", 3: "invoiced"}
WT_TYPE = {0: "inbound", 1: "outbound"}
WT_SOURCE = {0: "manual", 1: "interval", 2: "threshold"}
INVOICE_TYPE = {
    0: "subscription",
    1: "add_on",
    2: "credit",
    3: "one_off",
    4: "advance_charges",
    5: "progressive_billing",
}
INVOICE_STATUS = {
    0: "draft",
    1: "finalized",
    2: "voided",
    3: "generating",
    4: "failed",
    5: "open",
    6: "closed",
    7: "pending",
    8: "deleted",
}
PAYMENT_STATUS = {0: "pending", 1: "succeeded", 2: "failed"}

latest_metrics_bytes = b""
metrics_lock = threading.Lock()
healthy = False


def log_json(level, msg, **extra):
    payload = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "level": level,
        "service": SERVICE_NAME,
        "message": msg,
        **extra,
    }
    print(json.dumps(payload), flush=True)


def emit_otlp_span(name, start_ts, end_ts, attrs, ok=True, err_msg=""):
    if not OTLP_HTTP:
        return
    try:
        otlp_attrs = []
        for k, v in attrs.items():
            if isinstance(v, bool):
                otlp_attrs.append({"key": k, "value": {"boolValue": v}})
            elif isinstance(v, int):
                otlp_attrs.append({"key": k, "value": {"intValue": str(v)}})
            elif isinstance(v, float):
                otlp_attrs.append({"key": k, "value": {"doubleValue": v}})
            else:
                otlp_attrs.append({"key": k, "value": {"stringValue": str(v)[:256]}})

        body = json.dumps(
            {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [{"key": "service.name", "value": {"stringValue": SERVICE_NAME}}]
                        },
                        "scopeSpans": [
                            {
                                "scope": {"name": "publicai.lago.exporter"},
                                "spans": [
                                    {
                                        "traceId": secrets.token_hex(16),
                                        "spanId": secrets.token_hex(8),
                                        "name": name,
                                        "kind": 1,
                                        "startTimeUnixNano": str(int(start_ts * 1e9)),
                                        "endTimeUnixNano": str(int(max(end_ts, start_ts + 0.001) * 1e9)),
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
        req = urllib.request.Request(
            f"{OTLP_HTTP}/v1/traces",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=3).close()
    except Exception:
        pass


def collect_snapshot(db_url):
    registry = CollectorRegistry()

    g_up = Gauge("lago_exporter_up", "Whether the last Lago DB collection succeeded", registry=registry)
    g_dur = Gauge(
        "lago_exporter_scrape_duration_seconds",
        "Duration of Lago PostgreSQL KPI snapshot query in seconds",
        registry=registry,
    )

    g_cust_total = Gauge("lago_customers_total", "Total active Lago customers", registry=registry)
    g_cust_24h = Gauge("lago_customers_new_24h", "New Lago customers created in last 24h", registry=registry)
    g_cust_7d = Gauge("lago_customers_new_7d", "New Lago customers created in last 7d", registry=registry)
    g_cust_refresh = Gauge(
        "lago_customers_awaiting_wallet_refresh",
        "Customers currently flagged awaiting_wallet_refresh",
        registry=registry,
    )

    g_subs = Gauge(
        "lago_subscriptions_total",
        "Total Lago subscriptions by plan_code and status",
        ["plan_code", "status"],
        registry=registry,
    )

    g_wallets = Gauge("lago_wallets_total", "Total Lago prepaid wallets by status", ["status"], registry=registry)
    g_wallet_bal = Gauge(
        "lago_wallets_balance_dollars",
        "Total ledger prepaid balance across active Lago wallets in USD",
        registry=registry,
    )
    g_wallet_ongoing = Gauge(
        "lago_wallets_ongoing_balance_dollars",
        "Total real-time ongoing remaining balance across active Lago wallets in USD",
        registry=registry,
    )
    g_wallet_consumed = Gauge(
        "lago_wallets_consumed_dollars",
        "Cumulative consumed credit value across Lago wallets in USD",
        registry=registry,
    )
    g_wallet_depleted = Gauge(
        "lago_wallets_depleted_total",
        "Active Lago wallets with zero/depleted ongoing balance",
        registry=registry,
    )

    g_wt_count = Gauge(
        "lago_wallet_transactions_total",
        "Lago wallet transactions count by type, funding category, settlement status, and trigger source",
        ["transaction_type", "transaction_status", "status", "source"],
        registry=registry,
    )
    g_wt_amount = Gauge(
        "lago_wallet_transactions_amount_dollars",
        "Lago wallet transactions total USD amount by type, funding category, and settlement status",
        ["transaction_type", "transaction_status", "status"],
        registry=registry,
    )
    g_wt_24h_amount = Gauge(
        "lago_wallet_transactions_24h_amount_dollars",
        "Lago wallet transactions USD volume in the last 24h by type and funding category",
        ["transaction_type", "transaction_status"],
        registry=registry,
    )

    g_inv_count = Gauge(
        "lago_invoices_total",
        "Lago invoices count by invoice_type, status, and payment_status",
        ["invoice_type", "status", "payment_status"],
        registry=registry,
    )
    g_inv_amount = Gauge(
        "lago_invoices_amount_dollars",
        "Lago finalized invoice total USD value by invoice_type and payment_status",
        ["invoice_type", "payment_status"],
        registry=registry,
    )
    g_inv_overdue = Gauge(
        "lago_invoices_overdue_total",
        "Finalized Lago invoices that are payment_overdue or payment failed",
        registry=registry,
    )

    g_events_1h = Gauge(
        "lago_events_1h_total",
        "Billable usage events ingested into Lago in the last 1 hour by metric code",
        ["code"],
        registry=registry,
    )
    g_events_24h = Gauge(
        "lago_events_24h_total",
        "Billable usage events ingested into Lago in the last 24 hours by metric code",
        ["code"],
        registry=registry,
    )

    start_ts = time.time()
    try:
        with psycopg.connect(db_url, connect_timeout=10) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                # 1. Customers
                cur.execute(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE deleted_at IS NULL),
                        COUNT(*) FILTER (WHERE deleted_at IS NULL AND created_at >= NOW() - INTERVAL '24 hours'),
                        COUNT(*) FILTER (WHERE deleted_at IS NULL AND created_at >= NOW() - INTERVAL '7 days'),
                        COUNT(*) FILTER (WHERE deleted_at IS NULL AND COALESCE(awaiting_wallet_refresh, false) = true)
                    FROM customers
                    """
                )
                c_tot, c_24h, c_7d, c_ref = cur.fetchone()
                g_cust_total.set(c_tot or 0)
                g_cust_24h.set(c_24h or 0)
                g_cust_7d.set(c_7d or 0)
                g_cust_refresh.set(c_ref or 0)

                # 2. Subscriptions by plan
                cur.execute(
                    """
                    SELECT COALESCE(p.code, 'unknown'), s.status, COUNT(*)
                    FROM subscriptions s
                    LEFT JOIN plans p ON p.id = s.plan_id
                    GROUP BY COALESCE(p.code, 'unknown'), s.status
                    """
                )
                for plan_code, st, cnt in cur.fetchall():
                    g_subs.labels(
                        plan_code=str(plan_code),
                        status=SUBSCRIPTION_STATUS.get(st, str(st)),
                    ).set(cnt or 0)

                # 3. Wallets summary
                cur.execute("SELECT status, COUNT(*) FROM wallets GROUP BY status")
                for st, cnt in cur.fetchall():
                    g_wallets.labels(status=WALLET_STATUS.get(st, str(st))).set(cnt or 0)

                cur.execute(
                    """
                    SELECT
                        COALESCE(SUM(balance_cents) FILTER (WHERE status = 0), 0) / 100.0,
                        COALESCE(SUM(ongoing_balance_cents) FILTER (WHERE status = 0), 0) / 100.0,
                        COALESCE(SUM(consumed_amount_cents), 0) / 100.0,
                        COUNT(*) FILTER (WHERE status = 0 AND (COALESCE(depleted_ongoing_balance, false) = true OR COALESCE(ongoing_balance_cents, 0) <= 0))
                    FROM wallets
                    """
                )
                w_bal, w_ong, w_con, w_dep = cur.fetchone()
                g_wallet_bal.set(float(w_bal or 0))
                g_wallet_ongoing.set(float(w_ong or 0))
                g_wallet_consumed.set(float(w_con or 0))
                g_wallet_depleted.set(int(w_dep or 0))

                # 4. Wallet transactions
                cur.execute(
                    """
                    SELECT transaction_type, transaction_status, status, COALESCE(source, 0), COUNT(*), COALESCE(SUM(amount::numeric), 0)
                    FROM wallet_transactions
                    GROUP BY transaction_type, transaction_status, status, COALESCE(source, 0)
                    """
                )
                wt_amt_agg = {}
                for t_type, t_stat, st, src, cnt, amt in cur.fetchall():
                    l_type = WT_TYPE.get(t_type, str(t_type))
                    l_tstat = WT_TX_STATUS.get(t_stat, str(t_stat))
                    l_st = WT_STATUS.get(st, str(st))
                    l_src = WT_SOURCE.get(src, str(src))
                    g_wt_count.labels(
                        transaction_type=l_type,
                        transaction_status=l_tstat,
                        status=l_st,
                        source=l_src,
                    ).set(int(cnt or 0))
                    wt_amt_agg[(l_type, l_tstat, l_st)] = wt_amt_agg.get((l_type, l_tstat, l_st), 0.0) + float(amt or 0)

                for (l_type, l_tstat, l_st), total_amt in wt_amt_agg.items():
                    g_wt_amount.labels(
                        transaction_type=l_type,
                        transaction_status=l_tstat,
                        status=l_st,
                    ).set(total_amt)

                cur.execute(
                    """
                    SELECT transaction_type, transaction_status, COALESCE(SUM(amount::numeric), 0)
                    FROM wallet_transactions
                    WHERE status = 1 AND created_at >= NOW() - INTERVAL '24 hours'
                    GROUP BY transaction_type, transaction_status
                    """
                )
                for t_type, t_stat, amt in cur.fetchall():
                    g_wt_24h_amount.labels(
                        transaction_type=WT_TYPE.get(t_type, str(t_type)),
                        transaction_status=WT_TX_STATUS.get(t_stat, str(t_stat)),
                    ).set(float(amt or 0))

                # 5. Invoices
                cur.execute(
                    """
                    SELECT invoice_type, status, payment_status, COUNT(*), COALESCE(SUM(total_amount_cents), 0) / 100.0
                    FROM invoices
                    GROUP BY invoice_type, status, payment_status
                    """
                )
                inv_amt_agg = {}
                for itype, st, pstat, cnt, amt in cur.fetchall():
                    l_itype = INVOICE_TYPE.get(itype, str(itype))
                    l_st = INVOICE_STATUS.get(st, str(st))
                    l_pstat = PAYMENT_STATUS.get(pstat, str(pstat))
                    g_inv_count.labels(
                        invoice_type=l_itype,
                        status=l_st,
                        payment_status=l_pstat,
                    ).set(int(cnt or 0))
                    if st == 1:  # finalized
                        inv_amt_agg[(l_itype, l_pstat)] = inv_amt_agg.get((l_itype, l_pstat), 0.0) + float(amt or 0)

                for (l_itype, l_pstat), total_amt in inv_amt_agg.items():
                    g_inv_amount.labels(invoice_type=l_itype, payment_status=l_pstat).set(total_amt)

                cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM invoices
                    WHERE status = 1 AND (COALESCE(payment_overdue, false) = true OR payment_status = 2)
                    """
                )
                g_inv_overdue.set(int(cur.fetchone()[0] or 0))

                # 6. Recent billable usage events (bounded by billable metric code)
                cur.execute(
                    """
                    SELECT
                        COALESCE(code, 'unknown'),
                        COUNT(*) FILTER (WHERE created_at >= NOW() - INTERVAL '1 hour'),
                        COUNT(*)
                    FROM events
                    WHERE deleted_at IS NULL AND created_at >= NOW() - INTERVAL '24 hours'
                    GROUP BY COALESCE(code, 'unknown')
                    """
                )
                rows = cur.fetchall()
                if not rows:
                    g_events_1h.labels(code="tokens").set(0)
                    g_events_24h.labels(code="tokens").set(0)
                for code, cnt_1h, cnt_24h in rows:
                    g_events_1h.labels(code=str(code)[:64]).set(int(cnt_1h or 0))
                    g_events_24h.labels(code=str(code)[:64]).set(int(cnt_24h or 0))

        dur = time.time() - start_ts
        g_up.set(1)
        g_dur.set(dur)
        emit_otlp_span(
            "lago.business_metrics.collect",
            start_ts,
            time.time(),
            {"lago.customers_total": int(c_tot or 0), "lago.scrape_duration_ms": round(dur * 1000, 2)},
            ok=True,
        )
        return generate_latest(registry), True
    except Exception as exc:
        dur = time.time() - start_ts
        g_up.set(0)
        g_dur.set(dur)
        log_json("ERROR", "Failed to collect Lago business metrics", error=str(exc))
        emit_otlp_span("lago.business_metrics.collect", start_ts, time.time(), {}, ok=False, err_msg=str(exc))
        return generate_latest(registry), False


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/health") or self.path.startswith("/ready"):
            code = 200 if healthy else 503
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": healthy}).encode("utf-8"))
            return
        if self.path.startswith("/metrics"):
            with metrics_lock:
                body = latest_metrics_bytes
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


def poll_loop(db_url):
    global latest_metrics_bytes, healthy
    while True:
        payload, ok = collect_snapshot(db_url)
        with metrics_lock:
            latest_metrics_bytes = payload
            healthy = ok
        time.sleep(POLL_INTERVAL)


def main():
    global latest_metrics_bytes, healthy
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        log_json("ERROR", "DATABASE_URL is required")
        sys.exit(1)

    log_json("INFO", "Starting Lago Business Metrics Exporter", port=PORT, poll_interval=POLL_INTERVAL)
    latest_metrics_bytes, healthy = collect_snapshot(db_url)
    t = threading.Thread(target=poll_loop, args=(db_url,), daemon=True)
    t.start()

    server = HTTPServer(("0.0.0.0", PORT), MetricsHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
