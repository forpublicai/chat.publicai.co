const HEALTH_CHECK_URL =
  process.env.HEALTH_CHECK_URL ||
  "http://health-check-service.platform.svc.cluster.local:8000";

export const HEALTH_REVALIDATE_SECONDS = 30;
const MAX_ERROR_LENGTH = 240;

let memoryCache = {
  timestamp: 0,
  data: null,
  promise: null,
};

/**
 * Sanitize an error message so it is safe for public exposure.
 * Strips tokens, API keys, credentials, URLs, IP addresses, and internal hostnames.
 */
export function sanitizeError(rawError) {
  if (rawError === null || rawError === undefined) return null;
  let text = String(rawError).replace(/\s+/g, " ").trim();
  if (!text) return null;

  // Redact Bearer / Basic auth headers
  text = text.replace(/\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+/gi, "$1 [REDACTED]");

  // Redact common API key prefixes (OpenAI/LiteLLM, Zuplo, HuggingFace, AWS, GitHub, etc.)
  text = text.replace(
    /\b(sk|zpka|hf|ghp|gho|xoxb|xoxp|AKIA|ASIA)[-_A-Za-z0-9]{8,}\b/g,
    "[REDACTED]"
  );

  // Redact key=value / "key": "value" secret patterns
  text = text.replace(
    /((?:api[_-]?key|token|secret|password|authorization)["']?\s*[:=]\s*["']?)[^\s"',}]+/gi,
    "$1[REDACTED]"
  );

  // Redact URLs (prevents leaking internal endpoints or upstream provider URLs)
  text = text.replace(/https?:\/\/[^\s"'<>)\]]+/gi, "[REDACTED_URL]");

  // Redact internal k8s service hostnames
  text = text.replace(
    /\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.svc(?:\.cluster\.local)?(?::\d+)?\b/gi,
    "[INTERNAL_HOST]"
  );

  // Redact IPv4 addresses
  text = text.replace(/\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g, "[REDACTED_IP]");

  if (text.length > MAX_ERROR_LENGTH) {
    text = text.slice(0, MAX_ERROR_LENGTH - 3).trimEnd() + "...";
  }

  return text;
}

/**
 * Map a check-level script error to a safe generic public message.
 */
function sanitizeCheckError(rawError) {
  if (!rawError) return null;
  const lower = String(rawError).toLowerCase();
  if (lower.includes("timed out") || lower.includes("timeout")) {
    return "Health check timed out";
  }
  return "Health check execution failed";
}

function buildLayer(rawLayer, { includeSupplier = false, nowSec }) {
  const intervalSeconds = Number(rawLayer?.interval_seconds) || 300;
  const lastRunTs = Number(rawLayer?.last_run_timestamp) || 0;
  const ageSeconds =
    lastRunTs > 0 ? Math.max(0, Math.round(nowSec - lastRunTs)) : null;
  // Stale if never run or older than 2x the check interval + 120s execution buffer
  const stale =
    lastRunTs <= 0 || ageSeconds > intervalSeconds * 2 + 120;

  const rawResults = Array.isArray(rawLayer?.results) ? rawLayer.results : [];
  const models = rawResults.map((item) => {
    const ok = Boolean(item.success);
    const ttft =
      typeof item.ttft === "number" && Number.isFinite(item.ttft)
        ? Number(item.ttft.toFixed(3))
        : null;

    const base = {
      model: String(item.model || item.model_name || ""),
      status: ok ? "ok" : "error",
      ttft_seconds: ok ? ttft : null,
      error: ok ? null : sanitizeError(item.error),
      consecutive_failures: ok ? 0 : Number(item.consecutive_failures) || 1,
      failing_since: ok ? null : item.failing_since || null,
    };

    if (includeSupplier) {
      return {
        model: base.model,
        model_name: String(item.model_name || base.model.split(":")[0] || ""),
        supplier: item.supplier ? String(item.supplier) : null,
        status: base.status,
        ttft_seconds: base.ttft_seconds,
        error: base.error,
        consecutive_failures: base.consecutive_failures,
        failing_since: base.failing_since,
      };
    }

    return base;
  });

  // Sort failures first, then alphabetically by model
  models.sort((a, b) => {
    if (a.status !== b.status) return a.status === "error" ? -1 : 1;
    return a.model.localeCompare(b.model);
  });

  const failed = models.filter((m) => m.status === "error").length;
  const passed = models.length - failed;

  return {
    last_run_at: rawLayer?.last_run_at || null,
    age_seconds: ageSeconds,
    interval_seconds: intervalSeconds,
    stale,
    check_error: sanitizeCheckError(rawLayer?.check_error),
    counts: { total: models.length, passed, failed },
    models,
  };
}

function buildDiagnosis(suppliersLayer, routerLayer, zuploLayer) {
  const byModel = new Map();

  const ensureEntry = (modelName) => {
    if (!byModel.has(modelName)) {
      byModel.set(modelName, {
        model: modelName,
        failing_layers: new Set(),
        affected_suppliers: new Set(),
      });
    }
    return byModel.get(modelName);
  };

  for (const item of suppliersLayer.models) {
    if (item.status === "error") {
      const entry = ensureEntry(item.model_name || item.model);
      entry.failing_layers.add("suppliers");
      if (item.supplier) entry.affected_suppliers.add(item.supplier);
    }
  }

  for (const item of routerLayer.models) {
    if (item.status === "error") {
      const entry = ensureEntry(item.model);
      entry.failing_layers.add("router");
    }
  }

  for (const item of zuploLayer.models) {
    if (item.status === "error") {
      const entry = ensureEntry(item.model);
      entry.failing_layers.add("zuplo");
    }
  }

  const layerOrder = ["suppliers", "router", "zuplo"];
  return Array.from(byModel.values())
    .map((entry) => {
      const failingLayers = layerOrder.filter((l) =>
        entry.failing_layers.has(l)
      );
      let likelyRootCause = "unknown";
      if (failingLayers.includes("suppliers")) {
        likelyRootCause = "supplier";
      } else if (failingLayers.includes("router")) {
        likelyRootCause = "router";
      } else if (failingLayers.includes("zuplo")) {
        likelyRootCause = "zuplo";
      }

      return {
        model: entry.model,
        failing_layers: failingLayers,
        likely_root_cause: likelyRootCause,
        affected_suppliers: Array.from(entry.affected_suppliers).sort(),
      };
    })
    .sort((a, b) => a.model.localeCompare(b.model));
}

export function shapeHealthPayload(rawPayload, nowSec = Date.now() / 1000) {
  const rawLayers = rawPayload?.layers || {};

  const suppliers = buildLayer(rawLayers.suppliers, {
    includeSupplier: true,
    nowSec,
  });
  const router = buildLayer(rawLayers.publicai_router, {
    includeSupplier: false,
    nowSec,
  });
  const zuplo = buildLayer(rawLayers.zuplo, {
    includeSupplier: false,
    nowSec,
  });

  const totalFailures =
    suppliers.counts.failed + router.counts.failed + zuplo.counts.failed;
  const anyCheckError = Boolean(
    suppliers.check_error || router.check_error || zuplo.check_error
  );
  const anyStale = Boolean(suppliers.stale || router.stale || zuplo.stale);

  let overallStatus = "ok";
  if (totalFailures > 0 || anyCheckError) {
    overallStatus = "degraded";
  } else if (anyStale) {
    overallStatus = "stale";
  }

  const diagnosis = buildDiagnosis(suppliers, router, zuplo);

  const stripCounts = ({ counts, ...rest }) => rest;

  return {
    generated_at: new Date(nowSec * 1000).toISOString(),
    overall_status: overallStatus,
    summary: {
      total_failures: totalFailures,
      by_layer: {
        suppliers: suppliers.counts,
        router: router.counts,
        zuplo: zuplo.counts,
      },
    },
    layers: {
      suppliers: stripCounts(suppliers),
      router: stripCounts(router),
      zuplo: stripCounts(zuplo),
    },
    diagnosis,
  };
}

export function filterHealthPayload(payload, { failuresOnly = false, sources = null } = {}) {
  const validSources = ["suppliers", "router", "zuplo"];
  const selectedSources =
    sources && sources.length > 0
      ? sources.filter((s) => validSources.includes(s))
      : validSources;

  const filteredLayers = {};
  for (const key of selectedSources) {
    const layer = payload.layers[key];
    if (!layer) continue;
    filteredLayers[key] = {
      ...layer,
      models: failuresOnly
        ? layer.models.filter((m) => m.status === "error")
        : layer.models,
    };
  }

  return {
    ...payload,
    layers: filteredLayers,
  };
}

async function fetchHealthResults() {
  const url = `${HEALTH_CHECK_URL.replace(/\/$/, "")}/results`;
  const res = await fetch(url, {
    cache: "no-store",
    signal: AbortSignal.timeout(5000),
  });

  if (!res.ok) {
    throw new Error(`Health check service returned HTTP ${res.status}`);
  }

  const raw = await res.json();
  return shapeHealthPayload(raw);
}

export async function getCachedHealth(forceRefresh = false) {
  const now = Date.now();
  const cacheTtlMs = HEALTH_REVALIDATE_SECONDS * 1000;

  if (
    !forceRefresh &&
    memoryCache.data &&
    now - memoryCache.timestamp < cacheTtlMs
  ) {
    return memoryCache.data;
  }

  if (!memoryCache.promise) {
    memoryCache.promise = fetchHealthResults()
      .then((data) => {
        memoryCache.data = data;
        memoryCache.timestamp = Date.now();
        memoryCache.promise = null;
        return data;
      })
      .catch((err) => {
        memoryCache.promise = null;
        if (memoryCache.data) {
          console.warn(
            "Returning stale cached health data after fetch error:",
            err.message
          );
          return memoryCache.data;
        }
        throw err;
      });
  }

  return memoryCache.promise;
}
