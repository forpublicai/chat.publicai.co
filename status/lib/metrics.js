import crypto from "crypto";
import fs from "fs";
import path from "path";
import { recordUpstreamFetch } from "@/lib/telemetry";

const PROMETHEUS_URL = process.env.PROMETHEUS_URL || "http://localhost:9090";
const CLICKHOUSE_PROMETHEUS_URL = process.env.CLICKHOUSE_PROMETHEUS_URL || "";
const RANGE_WINDOW_DAYS = 30;
const RANGE_WINDOW_SECONDS = RANGE_WINDOW_DAYS * 24 * 3600;
export const RANGE_STEP_SECONDS = 900; // 15-minute resolution for 30-day history
const TOTAL_30_DAYS_SLOTS = RANGE_WINDOW_SECONDS / RANGE_STEP_SECONDS; // 2,880 15-minute slots in 30 days
export const METRICS_REVALIDATE_SECONDS = 300; // 5 minutes
const PROMETHEUS_FETCH_TIMEOUT_MS = 15000;
const BACKGROUND_REFRESH_RETRY_MS = 30000;

// In-memory cache fallback keyed by backend ("prometheus" | "clickstack")
let memoryCache = {
  prometheus: { timestamp: 0, lastAttemptAt: 0, data: null, promise: null },
  clickstack: { timestamp: 0, lastAttemptAt: 0, data: null, promise: null },
};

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

const PROMETHEUS_USER = process.env.PROMETHEUS_USER || "";
const PROMETHEUS_PASSWORD = process.env.PROMETHEUS_PASSWORD || "";

function resolveMetricsEndpoint(backend = "prometheus") {
  const rawBase =
    backend === "clickstack" && CLICKHOUSE_PROMETHEUS_URL
      ? CLICKHOUSE_PROMETHEUS_URL
      : PROMETHEUS_URL;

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

  if (!headers["Authorization"] && backend !== "clickstack" && (PROMETHEUS_USER || PROMETHEUS_PASSWORD)) {
    const credentials = Buffer.from(`${PROMETHEUS_USER}:${PROMETHEUS_PASSWORD}`).toString("base64");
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
  try {
    const url = `${baseUrl}/api/v1/query?query=${encodeURIComponent(query)}`;
    const res = await fetch(url, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(PROMETHEUS_FETCH_TIMEOUT_MS),
    });
    if (!res.ok) {
      console.error(`Prometheus instant query failed (${backend}): ${res.status} ${res.statusText} (${query})`);
      return [];
    }
    const data = await res.json();
    return data?.data?.result || [];
  } catch (err) {
    console.error(`Error querying Prometheus instant (${backend}, ${query}):`, err);
    return [];
  }
}

async function fetchPrometheusRange(query, start, end, step = RANGE_STEP_SECONDS, backend = "prometheus") {
  const { baseUrl, headers } = resolveMetricsEndpoint(backend);
  try {
    const url = `${baseUrl}/api/v1/query_range?query=${encodeURIComponent(
      query
    )}&start=${start}&end=${end}&step=${step}`;
    const res = await fetch(url, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(PROMETHEUS_FETCH_TIMEOUT_MS),
    });
    if (!res.ok) {
      console.error(`Prometheus range query failed (${backend}): ${res.status} ${res.statusText} (${query})`);
      return [];
    }
    const data = await res.json();
    return data?.data?.result || [];
  } catch (err) {
    console.error(`Error querying Prometheus range (${backend}, ${query}):`, err);
    return [];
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

function processMetricData(successInstant, ttftInstant, successRange, ttftRange) {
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

  // Map Range success values by metric target string
  const rangeMap = new Map();
  for (const item of successRange || []) {
    const rawTarget = item.metric?.model;
    if (rawTarget) {
      rangeMap.set(rawTarget, item.values || []);
    }
  }

  const now = Math.floor(Date.now() / 1000);
  const thirtyDaysAgo = now - RANGE_WINDOW_SECONDS;
  const VISUAL_BARS = 60; // 60 slim bars across 30 days
  const barDuration = RANGE_WINDOW_SECONDS / VISUAL_BARS;
  const stepMinutes = Math.round(RANGE_STEP_SECONDS / 60);

  const processed = successInstant.map((item) => {
    const rawTarget = item.metric?.model || "Unknown Model";
    const { modelName, supplierName } = parseModelSupplier(rawTarget);
    const rawSuccessValues = rangeMap.get(rawTarget) || [];

    // Current latency
    const currentLatencyMs =
      instantTtftMap.get(rawTarget) ?? latestRangeTtftMap.get(rawTarget) ?? null;
    const currentLatency = currentLatencyMs !== null ? `~${currentLatencyMs}ms` : null;

    // 30-day average latency
    const avgLatencyMs = avgTtftMap.get(rawTarget) ?? currentLatencyMs ?? null;
    const avgLatency = avgLatencyMs !== null ? `~${avgLatencyMs}ms` : null;

    let successfulCount = 0;
    for (const v of rawSuccessValues) {
      if (v[1] === "1") {
        successfulCount++;
      }
    }

    // Operational status determined by the last 3 checks:
    // Operational: last 3 checks were ok
    // Down: last 3 checks were fails
    // Degraded: in-between
    let status = "Operational";
    let isOperational = true;

    if (rawSuccessValues.length > 0) {
      const recentChecks = rawSuccessValues.slice(-3);
      const recentSuccessCount = recentChecks.filter((v) => v[1] === "1").length;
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
      const lastReceivedSuccess = item.value?.[1] === "1";
      status = lastReceivedSuccess ? "Operational" : "Down";
      isOperational = lastReceivedSuccess;
    }

    // Exact formula: number of test success = 1 / TOTAL_30_DAYS_SLOTS * 100 (capped at 100% for inclusive range bounds)
    const percentageVal = Math.min(100, (successfulCount / TOTAL_30_DAYS_SLOTS) * 100);
    const uptimePercentage = `${percentageVal.toFixed(2)}%`;

    // Build the 30-day timeline across visual bars
    const historyBars = [];
    for (let i = 0; i < VISUAL_BARS; i++) {
      const barStart = thirtyDaysAgo + i * barDuration;
      const barEnd = barStart + barDuration;

      const samplesInBar = rawSuccessValues.filter((v) => v[0] >= barStart && v[0] < barEnd);

      let barStatus = "no-data";
      let barSuccessCount = 0;
      if (samplesInBar.length > 0) {
        barSuccessCount = samplesInBar.filter((v) => v[1] === "1").length;
        if (barSuccessCount === samplesInBar.length) {
          barStatus = "operational";
        } else if (barSuccessCount === 0) {
          barStatus = "down";
        } else {
          barStatus = "degraded";
        }
      }

      const dateLabel = new Date(barStart * 1000).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
      });

      historyBars.push({
        status: barStatus,
        value: barStatus === "operational" ? 1 : barStatus === "down" ? 0 : null,
        samplesCount: samplesInBar.length,
        timestamp: `${dateLabel}: ${
          samplesInBar.length > 0
            ? `${barSuccessCount}/${samplesInBar.length} checks operational (${stepMinutes}m interval)`
            : "No data recorded"
        }`,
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
      recordedCount: rawSuccessValues.length,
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

  const [pubSuccess, pubTtft, curSuccess, curTtft, supSuccess, supTtft] = await Promise.all([
    fetchPrometheusInstant("publicai_router_model_test_success", backend),
    fetchPrometheusInstant("publicai_router_model_ttft_seconds", backend),
    fetchPrometheusInstant("currentai_router_model_test_success", backend),
    fetchPrometheusInstant("currentai_router_model_ttft_seconds", backend),
    fetchPrometheusInstant("suppliers_model_test_success", backend),
    fetchPrometheusInstant("suppliers_model_ttft_seconds", backend),
  ]);

  const [pubRange, pubTtftRange, curRange, curTtftRange, supRange, supTtftRange] = await Promise.all([
    pubSuccess.length > 0
      ? fetchPrometheusRange("publicai_router_model_test_success", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
    pubSuccess.length > 0
      ? fetchPrometheusRange("publicai_router_model_ttft_seconds", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
    curSuccess.length > 0
      ? fetchPrometheusRange("currentai_router_model_test_success", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
    curSuccess.length > 0
      ? fetchPrometheusRange("currentai_router_model_ttft_seconds", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
    supSuccess.length > 0
      ? fetchPrometheusRange("suppliers_model_test_success", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
    supSuccess.length > 0
      ? fetchPrometheusRange("suppliers_model_ttft_seconds", thirtyDaysAgo, now, RANGE_STEP_SECONDS, backend)
      : Promise.resolve([]),
  ]);

  const publicAiItems = processMetricData(pubSuccess, pubTtft, pubRange, pubTtftRange);
  const currentAiItems = processMetricData(curSuccess, curTtft, curRange, curTtftRange);
  const supplierItems = processMetricData(supSuccess, supTtft, supRange, supTtftRange);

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
  const backend =
    requestedBackend === "clickstack" && CLICKHOUSE_PROMETHEUS_URL ? "clickstack" : "prometheus";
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
