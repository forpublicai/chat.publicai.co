import crypto from "crypto";
import fs from "fs";
import path from "path";
import { recordUpstreamFetch } from "./telemetry.js";

const RANGE_WINDOW_DAYS = 30;
const RANGE_WINDOW_SECONDS = RANGE_WINDOW_DAYS * 24 * 3600;
export const RANGE_STEP_SECONDS = 900; // 15-minute resolution for 30-day history
const RANGE_WINDOW_EXPR = "15m"; // Matches RANGE_STEP_SECONDS so avg_over_time tiles all 5m checks without gaps
const TOTAL_30_DAYS_SLOTS = RANGE_WINDOW_SECONDS / RANGE_STEP_SECONDS; // 2,880 15-minute windows in 30 days
export const RECENT_STATUS_WINDOW_SECONDS = 900; // 15-minute window for last 3 five-minute checks
export const RECENT_STATUS_STEP_SECONDS = 300; // 5-minute resolution matching health-check MINUTELY_INTERVAL_SECONDS
const FLOAT_EPSILON = 1e-6;
export const METRICS_REVALIDATE_SECONDS = 300; // 5 minutes
export const PROMETHEUS_FETCH_TIMEOUT_MS = 30000; // Above observed 24.1s 48h peak while bounding hangs
const BACKGROUND_REFRESH_RETRY_MS = 30000;

// Global singleton across Next.js route and instrumentation chunks inside the standalone Node worker
const memoryCache =
  globalThis.__PUBLICAI_STATUS_METRICS_CACHE__ ||
  (globalThis.__PUBLICAI_STATUS_METRICS_CACHE__ = {
    prometheus: { timestamp: 0, lastAttemptAt: 0, data: null, promise: null },
    clickstack: { timestamp: 0, lastAttemptAt: 0, data: null, promise: null },
  });

function getIgnoredModels() {
  const possiblePaths = [
    process.env.IGNORED_MODELS_FILE,
    path.join(process.cwd(), "ignored-models.txt"),
    path.join(process.cwd(), "status", "ignored-models.txt"),
  ].filter(Boolean);

  for (const filePath of possiblePaths) {
    try {
      if (fs.existsSync(filePath)) {
        const content = fs.readFileSync(filePath, "utf-8");
        return content
          .split("\n")
          .map((line) => line.trim())
          .filter((line) => line && !line.startsWith("#"))
          .map((name) => name.toLowerCase());
      }
    } catch (e) {
      console.warn(`Could not read ignore file at ${filePath}:`, e);
    }
  }
  return [];
}

function isModelIgnored(item, ignoredList) {
  if (!ignoredList || ignoredList.length === 0) return false;

  const rawTargetLower = (item.rawTarget || "").toLowerCase();
  const modelNameLower = (item.modelName || "").toLowerCase();
  const titleLower = (item.title || "").toLowerCase();

  for (const ignored of ignoredList) {
    if (
      rawTargetLower === ignored ||
      modelNameLower === ignored ||
      titleLower === ignored ||
      rawTargetLower.startsWith(ignored + ":") ||
      titleLower.startsWith(ignored + ":")
    ) {
      return true;
    }
  }
  return false;
}

function filterIgnoredItems(items) {
  const ignoredList = getIgnoredModels();
  if (ignoredList.length === 0) return items;
  return items.filter((item) => !isModelIgnored(item, ignoredList));
}

function getPrometheusTimeoutMs() {
  const configured = Number(process.env.PROMETHEUS_FETCH_TIMEOUT_MS);
  return Number.isFinite(configured) && configured > 0 ? configured : PROMETHEUS_FETCH_TIMEOUT_MS;
}

function resolveMetricsEndpoint(backend = "prometheus") {
  const prometheusUrl = process.env.PROMETHEUS_URL || "http://localhost:9090";
  const clickhousePrometheusUrl = process.env.CLICKHOUSE_PROMETHEUS_URL || "";
  const prometheusUser = process.env.PROMETHEUS_USER || "";
  const prometheusPassword = process.env.PROMETHEUS_PASSWORD || "";

  const rawBase =
    backend === "clickstack" && clickhousePrometheusUrl
      ? clickhousePrometheusUrl
      : prometheusUrl;

  const headers = {};
  let cleanBase = rawBase.replace(/\/$/, "");

  try {
    const parsed = new URL(cleanBase);
    if (parsed.username || parsed.password) {
      const creds = Buffer.from(
        `${decodeURIComponent(parsed.username)}:${decodeURIComponent(parsed.password)}`
      ).toString("base64");
      headers["Authorization"] = `Basic ${creds}`;
      parsed.username = "";
      parsed.password = "";
      cleanBase = parsed.toString().replace(/\/$/, "");
    }
  } catch {
    // Keep rawBase if URL parsing fails
  }

  if (!headers["Authorization"] && backend !== "clickstack" && (prometheusUser || prometheusPassword)) {
    const credentials = Buffer.from(`${prometheusUser}:${prometheusPassword}`).toString("base64");
    headers["Authorization"] = `Basic ${credentials}`;
  }

  return { baseUrl: cleanBase, headers };
}

function emitStatusOtlpSpan(name, startMs, endMs, attrs = {}, ok = true) {
  const otlpHttp = (process.env.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT || "").trim().replace(/\/$/, "");
  if (!otlpHttp) return;

  const serviceName = process.env.OTEL_SERVICE_NAME || "status-dashboard";
  const attributes = Object.entries(attrs).map(([key, val]) => {
    if (typeof val === "boolean") return { key, value: { boolValue: val } };
    if (typeof val === "number" && Number.isInteger(val)) return { key, value: { intValue: String(val) } };
    if (typeof val === "number") return { key, value: { doubleValue: val } };
    return { key, value: { stringValue: String(val) } };
  });

  const payload = {
    resourceSpans: [
      {
        resource: { attributes: [{ key: "service.name", value: { stringValue: serviceName } }] },
        scopeSpans: [
          {
            scope: { name: "publicai.status" },
            spans: [
              {
                traceId: crypto.randomBytes(16).toString("hex"),
                spanId: crypto.randomBytes(8).toString("hex"),
                name,
                kind: 3,
                startTimeUnixNano: String(BigInt(Math.round(startMs)) * 1000000n),
                endTimeUnixNano: String(BigInt(Math.max(Math.round(endMs), Math.round(startMs) + 1)) * 1000000n),
                attributes,
                status: { code: ok ? 1 : 2 },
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

async function fetchPrometheusInstant(query, backend = "prometheus") {
  const { baseUrl, headers } = resolveMetricsEndpoint(backend);
  const url = `${baseUrl}/api/v1/query?query=${encodeURIComponent(query)}`;
  try {
    const res = await fetch(url, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(getPrometheusTimeoutMs()),
    });
    if (!res.ok) {
      throw new Error(`Prometheus instant query HTTP ${res.status} ${res.statusText} (${query})`);
    }
    const data = await res.json();
    if (data?.status !== "success" || !Array.isArray(data?.data?.result)) {
      throw new Error(
        `Prometheus instant query invalid response (${data?.status || "unknown"}: ${data?.error || "missing result"}) for ${query}`
      );
    }
    return data.data.result;
  } catch (err) {
    console.error(`Error querying Prometheus instant (${backend}, ${query}):`, err);
    throw err;
  }
}

async function fetchPrometheusRange(query, start, end, step = RANGE_STEP_SECONDS, backend = "prometheus") {
  const { baseUrl, headers } = resolveMetricsEndpoint(backend);
  const url = `${baseUrl}/api/v1/query_range?query=${encodeURIComponent(
    query
  )}&start=${start}&end=${end}&step=${step}`;
  try {
    const res = await fetch(url, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(getPrometheusTimeoutMs()),
    });
    if (!res.ok) {
      throw new Error(`Prometheus range query HTTP ${res.status} ${res.statusText} (${query})`);
    }
    const data = await res.json();
    if (data?.status !== "success" || !Array.isArray(data?.data?.result)) {
      throw new Error(
        `Prometheus range query invalid response (${data?.status || "unknown"}: ${data?.error || "missing result"}) for ${query}`
      );
    }
    return data.data.result;
  } catch (err) {
    console.error(`Error querying Prometheus range (${backend}, ${query}):`, err);
    throw err;
  }
}

function parseModelSupplier(str) {
  if (!str) return { modelName: "Unknown", supplierName: "Unknown" };
  const lastColonIndex = str.lastIndexOf(":");
  if (lastColonIndex === -1) {
    return { modelName: str, supplierName: "default" };
  }
  return {
    modelName: str.substring(0, lastColonIndex),
    supplierName: str.substring(lastColonIndex + 1),
  };
}

export function processMetricData(
  successInstant,
  ttftInstant,
  successRange,
  ttftRange,
  recentSuccessRange = [],
  rangeEnd = Math.floor(Date.now() / 1000)
) {
  // Map instant TTFT values by metric target string
  const instantTtftMap = new Map();
  for (const item of ttftInstant || []) {
    const rawTarget = item.metric?.model;
    const val = parseFloat(item.value?.[1]);
    if (rawTarget && !isNaN(val) && val > 0) {
      instantTtftMap.set(rawTarget, Math.round(val * 1000));
    }
  }

  // Map 30-day Range TTFT values and compute 30-day average
  const avgTtftMap = new Map();
  const latestRangeTtftMap = new Map();
  for (const item of ttftRange || []) {
    const rawTarget = item.metric?.model;
    if (rawTarget && item.values && Array.isArray(item.values)) {
      const validNumbers = item.values
        .map((v) => parseFloat(v[1]))
        .filter((val) => !isNaN(val) && val > 0);

      if (validNumbers.length > 0) {
        const sum = validNumbers.reduce((acc, v) => acc + v, 0);
        const avgMs = Math.round((sum / validNumbers.length) * 1000);
        avgTtftMap.set(rawTarget, avgMs);
        const lastVal = validNumbers[validNumbers.length - 1];
        latestRangeTtftMap.set(rawTarget, Math.round(lastVal * 1000));
      }
    }
  }

  // Map 30-day 15m avg_over_time success ratios (each value in [0, 1] covers (ts - 900s, ts])
  const rangeMap = new Map();
  for (const item of successRange || []) {
    const rawTarget = item.metric?.model;
    if (rawTarget && Array.isArray(item.values)) {
      const parsedValues = [];
      for (const v of item.values) {
        const ts = Number(v[0]);
        const rawVal = parseFloat(v[1]);
        if (Number.isFinite(ts) && Number.isFinite(rawVal)) {
          parsedValues.push({ ts, val: Math.min(1, Math.max(0, rawVal)) });
        }
      }
      rangeMap.set(rawTarget, parsedValues);
    }
  }

  // Map recent 15m step=300 success samples for 5-minute check status reactivity
  const recentRangeMap = new Map();
  for (const item of recentSuccessRange || []) {
    const rawTarget = item.metric?.model;
    if (rawTarget && Array.isArray(item.values)) {
      const parsedValues = [];
      for (const v of item.values) {
        const ts = Number(v[0]);
        const rawVal = parseFloat(v[1]);
        if (Number.isFinite(ts) && Number.isFinite(rawVal)) {
          parsedValues.push({ ts, val: rawVal });
        }
      }
      recentRangeMap.set(rawTarget, parsedValues);
    }
  }

  const thirtyDaysAgo = rangeEnd - RANGE_WINDOW_SECONDS;
  const VISUAL_BARS = 60; // 60 slim bars across 30 days (12h per bar = 48 x 15m windows)
  const barDuration = RANGE_WINDOW_SECONDS / VISUAL_BARS;
  const stepMinutes = Math.round(RANGE_STEP_SECONDS / 60);

  const processed = successInstant.map((item) => {
    const rawTarget = item.metric?.model || "Unknown Model";
    const { modelName, supplierName } = parseModelSupplier(rawTarget);
    const windowValues = rangeMap.get(rawTarget) || [];
    const recentSuccessValues = recentRangeMap.get(rawTarget) || [];

    // Current latency
    const currentLatencyMs =
      instantTtftMap.get(rawTarget) ?? latestRangeTtftMap.get(rawTarget) ?? null;
    const currentLatency = currentLatencyMs !== null ? `~${currentLatencyMs}ms` : null;

    // 30-day average latency
    const avgLatencyMs = avgTtftMap.get(rawTarget) ?? currentLatencyMs ?? null;
    const avgLatency = avgLatencyMs !== null ? `~${avgLatencyMs}ms` : null;

    // Sum per-window operational fractions from avg_over_time(m[15m]) so every 5m check contributes
    let successfulSlotSum = 0;
    for (const sample of windowValues) {
      successfulSlotSum += sample.val;
    }

    // Current operational status determined by the last 3 five-minute checks (15m window, step=300):
    // Operational: last 3 checks passed
    // Down: last 3 checks failed
    // Degraded: mix of passing and failing checks
    let status = "Operational";
    let isOperational = true;

    if (recentSuccessValues.length > 0) {
      const recentChecks = recentSuccessValues.slice(-3);
      const recentSuccessCount = recentChecks.filter((v) => v.val >= 1 - FLOAT_EPSILON).length;
      if (recentSuccessCount === recentChecks.length) {
        status = "Operational";
        isOperational = true;
      } else if (recentSuccessCount === 0) {
        status = "Down";
        isOperational = false;
      } else {
        status = "Degraded";
        isOperational = false;
      }
    } else {
      const instantVal = parseFloat(item.value?.[1]);
      const lastReceivedSuccess = Number.isFinite(instantVal) && instantVal >= 1 - FLOAT_EPSILON;
      status = lastReceivedSuccess ? "Operational" : "Down";
      isOperational = lastReceivedSuccess;
    }

    // 30-day uptime percentage: sum of 15m avg_over_time ratios / TOTAL_30_DAYS_SLOTS * 100
    const percentageVal = Math.min(100, (successfulSlotSum / TOTAL_30_DAYS_SLOTS) * 100);
    const uptimePercentage = `${percentageVal.toFixed(2)}%`;
    const successfulCount = Number(successfulSlotSum.toFixed(2));

    // Build the 30-day timeline across 60 visual bars (12h each).
    // Because gauge samples are binary {0, 1}, within each 15m avg_over_time window:
    //   avg === 1 iff every check in the window succeeded (min === 1)
    //   avg === 0 iff every check in the window failed    (max === 0)
    //   0 < avg < 1 iff the window had mixed pass/fail checks
    const historyBars = [];
    for (let i = 0; i < VISUAL_BARS; i++) {
      const barStart = thirtyDaysAgo + i * barDuration;
      const barEnd = barStart + barDuration;

      // Each avg_over_time(m[15m]) sample at ts covers (ts - 15m, ts]
      const samplesInBar = windowValues.filter((v) =>
        i === 0 ? v.ts >= barStart && v.ts <= barEnd : v.ts > barStart && v.ts <= barEnd
      );

      let barStatus = "no-data";
      let tooltipDetail = "No data recorded";
      if (samplesInBar.length > 0) {
        let fullyOperationalWindows = 0;
        let fullyDownWindows = 0;
        let barUptimeSum = 0;
        for (const s of samplesInBar) {
          barUptimeSum += s.val;
          if (s.val >= 1 - FLOAT_EPSILON) fullyOperationalWindows++;
          else if (s.val <= FLOAT_EPSILON) fullyDownWindows++;
        }

        if (fullyOperationalWindows === samplesInBar.length) {
          barStatus = "operational";
        } else if (fullyDownWindows === samplesInBar.length) {
          barStatus = "down";
        } else {
          barStatus = "degraded";
        }

        const rawBarPct = (barUptimeSum / samplesInBar.length) * 100;
        let barPctStr;
        if (barStatus === "operational") {
          barPctStr = "100.0";
        } else if (barStatus === "down") {
          barPctStr = "0.0";
        } else if (rawBarPct >= 99.95) {
          barPctStr = "99.9";
        } else if (rawBarPct < 0.05) {
          barPctStr = "0.1";
        } else {
          barPctStr = rawBarPct.toFixed(1);
        }

        tooltipDetail = `${barPctStr}% uptime (${fullyOperationalWindows}/${samplesInBar.length} ${stepMinutes}m windows fully operational)`;
      }

      const dateLabel = new Date(barStart * 1000).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
      });

      historyBars.push({
        status: barStatus,
        value: barStatus === "operational" ? 1 : barStatus === "down" ? 0 : null,
        samplesCount: samplesInBar.length,
        timestamp: `${dateLabel}: ${tooltipDetail}`,
        latency: currentLatencyMs || (barStatus === "operational" ? 90 : 0),
      });
    }

    return {
      rawTarget,
      title: rawTarget,
      modelName,
      supplierName,
      status,
      isOperational,
      uptimePercentage,
      successfulCount,
      totalCount: TOTAL_30_DAYS_SLOTS,
      recordedCount: windowValues.length,
      currentLatency,
      avgLatency,
      historyData: historyBars,
      startLabel: "30 days ago",
      endLabel: "Today",
    };
  });

  return filterIgnoredItems(processed);
}

export async function fetchAllMetrics(backend = "prometheus") {
  const startMs = Date.now();
  const now = Math.floor(startMs / 1000);
  const thirtyDaysAgo = now - RANGE_WINDOW_SECONDS;
  // Start at thirtyDaysAgo + RANGE_STEP_SECONDS so 2,880 avg_over_time[15m] points tile (thirtyDaysAgo, now] exactly
  const rangeStart = thirtyDaysAgo + RANGE_STEP_SECONDS;
  const recentStart = now - RECENT_STATUS_WINDOW_SECONDS;

  const [pubSuccess, pubTtft, curSuccess, curTtft, supSuccess, supTtft] = await Promise.all([
    fetchPrometheusInstant("publicai_router_model_test_success", backend),
    fetchPrometheusInstant("publicai_router_model_ttft_seconds", backend),
    fetchPrometheusInstant("currentai_router_model_test_success", backend),
    fetchPrometheusInstant("currentai_router_model_ttft_seconds", backend),
    fetchPrometheusInstant("suppliers_model_test_success", backend),
    fetchPrometheusInstant("suppliers_model_ttft_seconds", backend),
  ]);

  const [
    pubRange,
    pubTtftRange,
    pubRecentRange,
    curRange,
    curTtftRange,
    curRecentRange,
    supRange,
    supTtftRange,
    supRecentRange,
  ] = await Promise.all([
    pubSuccess.length > 0
      ? fetchPrometheusRange(
          `avg_over_time(publicai_router_model_test_success[${RANGE_WINDOW_EXPR}])`,
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    pubSuccess.length > 0
      ? fetchPrometheusRange(
          "publicai_router_model_ttft_seconds",
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    pubSuccess.length > 0
      ? fetchPrometheusRange(
          "publicai_router_model_test_success",
          recentStart,
          now,
          RECENT_STATUS_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    curSuccess.length > 0
      ? fetchPrometheusRange(
          `avg_over_time(currentai_router_model_test_success[${RANGE_WINDOW_EXPR}])`,
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    curSuccess.length > 0
      ? fetchPrometheusRange(
          "currentai_router_model_ttft_seconds",
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    curSuccess.length > 0
      ? fetchPrometheusRange(
          "currentai_router_model_test_success",
          recentStart,
          now,
          RECENT_STATUS_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    supSuccess.length > 0
      ? fetchPrometheusRange(
          `avg_over_time(suppliers_model_test_success[${RANGE_WINDOW_EXPR}])`,
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    supSuccess.length > 0
      ? fetchPrometheusRange(
          "suppliers_model_ttft_seconds",
          rangeStart,
          now,
          RANGE_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
    supSuccess.length > 0
      ? fetchPrometheusRange(
          "suppliers_model_test_success",
          recentStart,
          now,
          RECENT_STATUS_STEP_SECONDS,
          backend
        )
      : Promise.resolve([]),
  ]);

  const publicAiItems = processMetricData(pubSuccess, pubTtft, pubRange, pubTtftRange, pubRecentRange, now);
  const currentAiItems = processMetricData(curSuccess, curTtft, curRange, curTtftRange, curRecentRange, now);
  const supplierItems = processMetricData(supSuccess, supTtft, supRange, supTtftRange, supRecentRange, now);

  const endMs = Date.now();
  emitStatusOtlpSpan(
    "status.fetch_all_metrics",
    startMs,
    endMs,
    {
      "metrics.backend": backend,
      "metrics.duration_ms": endMs - startMs,
      "metrics.publicai_models": publicAiItems.length,
      "metrics.supplier_models": supplierItems.length,
    },
    true
  );

  return {
    backend,
    publicai_router: publicAiItems,
    currentai_router: currentAiItems,
    supply_model: supplierItems,
    supply_supplier: supplierItems,
    fetchedAt: new Date().toISOString(),
  };
}

function startMetricsRefresh(slot, backend) {
  if (!slot.promise) {
    const fetchStartedAt = Date.now();
    slot.lastAttemptAt = fetchStartedAt;
    slot.promise = fetchAllMetrics(backend)
      .then((data) => {
        slot.data = data;
        slot.timestamp = Date.now();
        slot.promise = null;
        recordUpstreamFetch({
          backend,
          durationMs: Date.now() - fetchStartedAt,
          ok: true,
          payload: data,
        });
        return data;
      })
      .catch((err) => {
        slot.promise = null;
        slot.lastAttemptAt = Date.now();
        console.error(`Failed to fetch ${backend} metrics:`, err);
        recordUpstreamFetch({
          backend,
          durationMs: Date.now() - fetchStartedAt,
          ok: false,
          payload: null,
        });
        emitStatusOtlpSpan("status.fetch_all_metrics", fetchStartedAt, Date.now(), { "metrics.backend": backend }, false);
        // Fallback to stale data if available
        if (slot.data) {
          return slot.data;
        }
        return {
          backend,
          publicai_router: [],
          currentai_router: [],
          supply_model: [],
          supply_supplier: [],
          fetchedAt: new Date().toISOString(),
        };
      });
  }

  return slot.promise;
}

export async function getCachedMetrics(forceRefresh = false, requestedBackend = "prometheus") {
  const clickhousePrometheusUrl = process.env.CLICKHOUSE_PROMETHEUS_URL || "";
  const backend =
    requestedBackend === "clickstack" && clickhousePrometheusUrl ? "clickstack" : "prometheus";
  const slot = memoryCache[backend] || memoryCache.prometheus;
  const now = Date.now();
  const cacheTtlMs = METRICS_REVALIDATE_SECONDS * 1000;

  if (!forceRefresh && slot.data) {
    // Stale-while-revalidate: return warm data immediately and refresh once in background when TTL expires
    if (now - slot.timestamp >= cacheTtlMs && !slot.promise && now - slot.lastAttemptAt >= BACKGROUND_REFRESH_RETRY_MS) {
      startMetricsRefresh(slot, backend);
    }
    return slot.data;
  }

  return startMetricsRefresh(slot, backend);
}
