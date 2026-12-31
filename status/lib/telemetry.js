import crypto from "crypto";

// Global singleton across Next.js route evaluations inside the standalone Node worker
const globalStore =
  globalThis.__PUBLICAI_STATUS_TELEMETRY__ ||
  (globalThis.__PUBLICAI_STATUS_TELEMETRY__ = {
    startedAtMs: Date.now(),
    pageViews: new Map(), // key: `${device_type}|${referrer}` -> count
    tabViews: new Map(), // key: tab -> count
    uiInteractions: new Map(), // key: `${action}|${tab}` -> count
    apiRequests: new Map(), // key: `${route}|${method}|${status}|${source}|${backend}|${cache}` -> count
    upstreamFetches: new Map(), // key: `${backend}|${status}` -> count
    sessions: new Map(), // key: sessionId -> lastSeenMs
    apiDurationHist: createHistogram([0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5]),
    clientLoadHist: createHistogram([0.1, 0.25, 0.5, 1, 2, 3, 5, 10]),
    upstreamDurationHist: createHistogram([0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]),
    monitoredTargets: new Map(), // key: `${source}|${status}` -> count
    sourceAvgUptime: new Map(), // key: source -> percentage
  });

function createHistogram(buckets) {
  return {
    buckets,
    counts: buckets.map(() => 0),
    infCount: 0,
    sum: 0,
    total: 0,
  };
}

function observeHistogram(hist, seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return;
  hist.sum += seconds;
  hist.total += 1;
  hist.infCount += 1;
  for (let i = 0; i < hist.buckets.length; i++) {
    if (seconds <= hist.buckets[i]) {
      hist.counts[i] += 1;
    }
  }
}

const MAX_SESSIONS = 5000;
const MAX_MAP_CARDINALITY = 128;
const ALLOWED_EVENTS = new Set(["pageview", "tab_switch"]);
const ALLOWED_API_ROUTES = new Set(["/", "/api/metrics", "/api/health"]);
const ALLOWED_API_METHODS = new Set(["GET", "HEAD"]);
const ALLOWED_API_SOURCES = new Set([
  "all",
  "ssr_home",
  "publicai_router",
  "currentai_router",
  "supply_model",
  "supply_supplier",
]);
const ALLOWED_API_BACKENDS = new Set(["prometheus", "clickstack"]);
const ALLOWED_API_CACHE = new Set(["hit", "cache", "refresh", "isr", "error"]);

function incMap(map, key, delta = 1) {
  if (!map.has(key) && map.size >= MAX_MAP_CARDINALITY) {
    return;
  }
  map.set(key, (map.get(key) || 0) + delta);
}

export function isHealthOrScraperAgent(userAgent = "") {
  return /(kube-probe|ELB-HealthChecker|Prometheus|otelcontribcol|GoogleHC)/i.test(userAgent);
}

export function classifyDevice(userAgent = "") {
  if (!userAgent) return "unknown";
  if (/(bot|crawler|spider|curl|wget|python|httpx|node)/i.test(userAgent)) return "bot_or_cli";
  if (/(ipad|tablet)/i.test(userAgent)) return "tablet";
  if (/(mobi|android|iphone)/i.test(userAgent)) return "mobile";
  return "desktop";
}

export function normalizeReferrer(rawRef = "") {
  if (!rawRef) return "direct";
  try {
    const host = new URL(rawRef).hostname.toLowerCase().replace(/^www\./, "");
    if (!host) return "direct";
    if (host.includes("publicai") || host.includes("ai-staging.chat")) return "publicai_internal";
    if (host.includes("google") || host.includes("bing") || host.includes("duckduckgo")) return "search";
    if (host.includes("github.com")) return "github";
    // Bucket all arbitrary external domains into a fixed label to prevent Prometheus cardinality explosion
    return "external";
  } catch {
    return "direct";
  }
}

export function logStructuredEvent(level, message, attrs = {}) {
  const record = {
    timestamp: new Date().toISOString(),
    level,
    service: process.env.OTEL_SERVICE_NAME || "status-dashboard",
    message,
    ...attrs,
  };
  if (level === "ERROR") {
    console.error(JSON.stringify(record));
  } else {
    console.log(JSON.stringify(record));
  }
}

export function emitOtlpSpan({
  name,
  kind = 1,
  startTimeMs,
  endTimeMs = Date.now(),
  attributes = {},
  ok = true,
  errorMessage = "",
}) {
  const otlpHttp = (process.env.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT || "").trim().replace(/\/$/, "");
  if (!otlpHttp) return;

  const serviceName = process.env.OTEL_SERVICE_NAME || "status-dashboard";
  const safeStart = typeof startTimeMs === "number" ? startTimeMs : Date.now() - 1;
  const safeEnd = Math.max(endTimeMs, safeStart + 1);

  const otlpAttrs = Object.entries(attributes)
    .filter(([, val]) => val !== undefined && val !== null)
    .map(([key, val]) => {
      if (typeof val === "boolean") return { key, value: { boolValue: val } };
      if (typeof val === "number" && Number.isInteger(val)) return { key, value: { intValue: String(val) } };
      if (typeof val === "number") return { key, value: { doubleValue: val } };
      return { key, value: { stringValue: String(val).slice(0, 256) } };
    });

  const payload = {
    resourceSpans: [
      {
        resource: {
          attributes: [{ key: "service.name", value: { stringValue: serviceName } }],
        },
        scopeSpans: [
          {
            scope: { name: "publicai.status" },
            spans: [
              {
                traceId: crypto.randomBytes(16).toString("hex"),
                spanId: crypto.randomBytes(8).toString("hex"),
                name,
                kind,
                startTimeUnixNano: String(Math.floor(safeStart * 1e6)),
                endTimeUnixNano: String(Math.floor(safeEnd * 1e6)),
                attributes: otlpAttrs,
                status: {
                  code: ok ? 1 : 2,
                  message: ok ? "" : String(errorMessage || "error").slice(0, 200),
                },
              },
            ],
          },
        ],
      },
    ],
  };

  fetch(`${otlpHttp}/v1/traces`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(3000),
  }).catch(() => {});
}

function pruneSessions(nowMs) {
  const cutoff = nowMs - 60 * 60 * 1000; // retain 1 hour window
  if (globalStore.sessions.size > 10000) {
    for (const [sid, ts] of globalStore.sessions.entries()) {
      if (ts < cutoff) globalStore.sessions.delete(sid);
    }
  }
  let active15m = 0;
  let active1h = 0;
  const cutoff15m = nowMs - 15 * 60 * 1000;
  for (const [sid, ts] of globalStore.sessions.entries()) {
    if (ts < cutoff) {
      globalStore.sessions.delete(sid);
    } else {
      active1h += 1;
      if (ts >= cutoff15m) active15m += 1;
    }
  }
  return { active15m, active1h };
}

export function recordClientEvent({
  event = "pageview",
  tab = "publicai-router",
  sessionId = "",
  userAgent = "",
  referrer = "",
  loadMs = null,
}) {
  if (isHealthOrScraperAgent(userAgent)) return;

  const nowMs = Date.now();
  const safeTab = ["publicai-router", "supply-model", "supply-supplier", "currentai-router"].includes(tab)
    ? tab
    : "other";
  const deviceType = classifyDevice(userAgent);
  const refBucket = normalizeReferrer(referrer);

  if (sessionId && typeof sessionId === "string" && sessionId.length <= 64) {
    if (!globalStore.sessions.has(sessionId) && globalStore.sessions.size >= MAX_SESSIONS) {
      pruneSessions(nowMs);
    }
    if (globalStore.sessions.has(sessionId) || globalStore.sessions.size < MAX_SESSIONS) {
      globalStore.sessions.set(sessionId, nowMs);
    }
  }

  const safeEvent = ALLOWED_EVENTS.has(event) ? event : "interaction";

  if (safeEvent === "pageview") {
    incMap(globalStore.pageViews, `${deviceType}|${refBucket}`);
    incMap(globalStore.tabViews, safeTab);
    if (typeof loadMs === "number" && loadMs >= 0 && loadMs < 120000) {
      observeHistogram(globalStore.clientLoadHist, loadMs / 1000);
    }
  } else if (safeEvent === "tab_switch") {
    incMap(globalStore.tabViews, safeTab);
    incMap(globalStore.uiInteractions, `tab_switch|${safeTab}`);
  } else {
    incMap(globalStore.uiInteractions, `interaction|${safeTab}`);
  }

  logStructuredEvent("INFO", `status.ui.${safeEvent}`, {
    event_type: safeEvent,
    tab: safeTab,
    device_type: deviceType,
    referrer: refBucket,
    load_ms: typeof loadMs === "number" ? Math.round(loadMs) : undefined,
  });

  const startMs = typeof loadMs === "number" && loadMs > 0 ? nowMs - Math.min(loadMs, 60000) : nowMs - 5;
  emitOtlpSpan({
    name: `status.ui.${safeEvent}`,
    kind: 1,
    startTimeMs: startMs,
    endTimeMs: nowMs,
    attributes: {
      "status.event": safeEvent,
      "status.tab": safeTab,
      "status.device_type": deviceType,
      "status.referrer": refBucket,
    },
    ok: true,
  });
}

export function recordApiRequest({
  route = "/api/metrics",
  method = "GET",
  status = 200,
  durationMs = 0,
  source = "all",
  backend = "prometheus",
  cacheStatus = "hit",
  userAgent = "",
  errorMessage = "",
}) {
  if (isHealthOrScraperAgent(userAgent)) return;

  const safeRoute = ALLOWED_API_ROUTES.has(route) ? route : "other";
  const safeMethod = ALLOWED_API_METHODS.has(method) ? method : "OTHER";
  const safeStatus = Number.isInteger(status) && status >= 100 && status < 600 ? status : 500;
  const safeSource = ALLOWED_API_SOURCES.has(source) ? source : "other";
  const safeBackend = ALLOWED_API_BACKENDS.has(backend) ? backend : "prometheus";
  const safeCache = ALLOWED_API_CACHE.has(cacheStatus) ? cacheStatus : "other";

  const endMs = Date.now();
  const startMs = Math.max(endMs - Math.max(durationMs, 1), 0);
  incMap(globalStore.apiRequests, `${safeRoute}|${safeMethod}|${safeStatus}|${safeSource}|${safeBackend}|${safeCache}`);
  observeHistogram(globalStore.apiDurationHist, Math.max(durationMs, 0) / 1000);

  emitOtlpSpan({
    name: `${safeMethod} ${safeRoute}`,
    kind: 1,
    startTimeMs: startMs,
    endTimeMs: endMs,
    attributes: {
      "http.method": safeMethod,
      "http.route": safeRoute,
      "http.status_code": safeStatus,
      "status.source": safeSource,
      "status.backend": safeBackend,
      "status.cache": safeCache,
    },
    ok: safeStatus < 500,
    errorMessage,
  });
}

export function recordUpstreamFetch({ backend = "prometheus", durationMs = 0, ok = true, payload = null }) {
  incMap(globalStore.upstreamFetches, `${backend}|${ok ? "success" : "error"}`);
  observeHistogram(globalStore.upstreamDurationHist, Math.max(durationMs, 0) / 1000);

  if (ok && payload) {
    const groups = {
      publicai_router: payload.publicai_router || [],
      currentai_router: payload.currentai_router || [],
      supply_model: payload.supply_model || [],
    };
    for (const [source, items] of Object.entries(groups)) {
      let op = 0;
      let deg = 0;
      let down = 0;
      let uptimeSum = 0;
      for (const item of items) {
        const up = parseFloat(item.uptimePercentage);
        if (Number.isFinite(up)) uptimeSum += up;
        if (item.isOperational && item.status !== "Degraded") op += 1;
        else if (item.status === "Degraded") deg += 1;
        else down += 1;
      }
      globalStore.monitoredTargets.set(`${source}|operational`, op);
      globalStore.monitoredTargets.set(`${source}|degraded`, deg);
      globalStore.monitoredTargets.set(`${source}|down`, down);
      if (items.length > 0) {
        globalStore.sourceAvgUptime.set(source, Number((uptimeSum / items.length).toFixed(3)));
      }
    }
  }
}

function escLabel(val) {
  return String(val).replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n");
}

function formatHistogramLines(metricName, helpText, hist) {
  const lines = [`# HELP ${metricName} ${helpText}`, `# TYPE ${metricName} histogram`];
  for (let i = 0; i < hist.buckets.length; i++) {
    lines.push(`${metricName}_bucket{le="${hist.buckets[i]}"} ${hist.counts[i]}`);
  }
  lines.push(`${metricName}_bucket{le="+Inf"} ${hist.infCount}`);
  lines.push(`${metricName}_sum ${hist.sum.toFixed(6)}`);
  lines.push(`${metricName}_count ${hist.total}`);
  return lines;
}

export function renderPrometheusMetrics() {
  const nowMs = Date.now();
  const { active15m, active1h } = pruneSessions(nowMs);
  const mem = process.memoryUsage();
  const lines = [];

  lines.push("# HELP status_active_sessions_15m Unique active Status Page visitor sessions in the last 15 minutes");
  lines.push("# TYPE status_active_sessions_15m gauge");
  lines.push(`status_active_sessions_15m ${active15m}`);

  lines.push("# HELP status_active_sessions_1h Unique active Status Page visitor sessions in the last 1 hour");
  lines.push("# TYPE status_active_sessions_1h gauge");
  lines.push(`status_active_sessions_1h ${active1h}`);

  lines.push("# HELP status_page_views_total Total Status Page views by device type and referrer");
  lines.push("# TYPE status_page_views_total counter");
  if (globalStore.pageViews.size === 0) {
    lines.push('status_page_views_total{device_type="desktop",referrer="direct"} 0');
  } else {
    for (const [key, count] of globalStore.pageViews.entries()) {
      const [device, ref] = key.split("|");
      lines.push(`status_page_views_total{device_type="${escLabel(device)}",referrer="${escLabel(ref)}"} ${count}`);
    }
  }

  lines.push("# HELP status_tab_views_total Total Status Page tab views and switches by category tab");
  lines.push("# TYPE status_tab_views_total counter");
  for (const defaultTab of ["publicai-router", "supply-model", "supply-supplier"]) {
    if (!globalStore.tabViews.has(defaultTab)) globalStore.tabViews.set(defaultTab, 0);
  }
  for (const [tab, count] of globalStore.tabViews.entries()) {
    lines.push(`status_tab_views_total{tab="${escLabel(tab)}"} ${count}`);
  }

  lines.push("# HELP status_ui_interactions_total Total interactive UI actions on the Status Page");
  lines.push("# TYPE status_ui_interactions_total counter");
  for (const [key, count] of globalStore.uiInteractions.entries()) {
    const [action, tab] = key.split("|");
    lines.push(`status_ui_interactions_total{action="${escLabel(action)}",tab="${escLabel(tab)}"} ${count}`);
  }

  lines.push("# HELP status_api_requests_total Total HTTP requests handled by Status Page server routes");
  lines.push("# TYPE status_api_requests_total counter");
  for (const [key, count] of globalStore.apiRequests.entries()) {
    const [route, method, status, source, backend, cache] = key.split("|");
    lines.push(
      `status_api_requests_total{route="${escLabel(route)}",method="${escLabel(method)}",status="${escLabel(status)}",source="${escLabel(source)}",backend="${escLabel(backend)}",cache="${escLabel(cache)}"} ${count}`
    );
  }

  lines.push("# HELP status_upstream_fetch_total Total upstream metric refreshes from Prometheus or ClickStack");
  lines.push("# TYPE status_upstream_fetch_total counter");
  for (const [key, count] of globalStore.upstreamFetches.entries()) {
    const [backend, status] = key.split("|");
    lines.push(`status_upstream_fetch_total{backend="${escLabel(backend)}",status="${escLabel(status)}"} ${count}`);
  }

  lines.push("# HELP status_monitored_targets Number of monitored models/endpoints by source and operational state");
  lines.push("# TYPE status_monitored_targets gauge");
  for (const [key, count] of globalStore.monitoredTargets.entries()) {
    const [source, status] = key.split("|");
    lines.push(`status_monitored_targets{source="${escLabel(source)}",status="${escLabel(status)}"} ${count}`);
  }

  lines.push("# HELP status_source_avg_uptime_percent Average 30-day uptime percentage across monitored targets by source");
  lines.push("# TYPE status_source_avg_uptime_percent gauge");
  for (const [source, pct] of globalStore.sourceAvgUptime.entries()) {
    lines.push(`status_source_avg_uptime_percent{source="${escLabel(source)}"} ${pct}`);
  }

  lines.push(
    ...formatHistogramLines(
      "status_api_duration_seconds",
      "Server-side HTTP response latency for Status Page routes",
      globalStore.apiDurationHist
    )
  );
  lines.push(
    ...formatHistogramLines(
      "status_client_load_duration_seconds",
      "Browser-reported Status Page initial load duration in seconds",
      globalStore.clientLoadHist
    )
  );
  lines.push(
    ...formatHistogramLines(
      "status_upstream_fetch_duration_seconds",
      "Duration of upstream Prometheus/ClickHouse metric refresh queries",
      globalStore.upstreamDurationHist
    )
  );

  lines.push("# HELP status_nodejs_memory_rss_bytes Resident set size of Status Page Node.js server");
  lines.push("# TYPE status_nodejs_memory_rss_bytes gauge");
  lines.push(`status_nodejs_memory_rss_bytes ${mem.rss}`);

  lines.push("# HELP status_nodejs_heap_used_bytes V8 heap bytes used by Status Page Node.js server");
  lines.push("# TYPE status_nodejs_heap_used_bytes gauge");
  lines.push(`status_nodejs_heap_used_bytes ${mem.heapUsed}`);

  lines.push("# HELP status_process_uptime_seconds Uptime of Status Page Node.js process in seconds");
  lines.push("# TYPE status_process_uptime_seconds gauge");
  lines.push(`status_process_uptime_seconds ${((nowMs - globalStore.startedAtMs) / 1000).toFixed(1)}`);

  return lines.join("\n") + "\n";
}
