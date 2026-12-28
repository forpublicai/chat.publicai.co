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

  // Redact Bearer / Basic auth headers and JWTs
  text = text.replace(/\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+/gi, "$1 [REDACTED]");
  text = text.replace(
    /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
    "[REDACTED_JWT]"
  );

  // Redact common API key prefixes (OpenAI/LiteLLM, Zuplo, AgentMail, Stripe, HuggingFace, AWS, GitHub, etc.)
  text = text.replace(
    /\b(sk|rk|zpka|am|hf|ghp|gho|xoxb|xoxp|AKIA|ASIA)[-_A-Za-z0-9]{8,}\b/g,
    "[REDACTED]"
  );

  // Redact email addresses (e.g. synthetic test accounts)
  text = text.replace(
    /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g,
    "[REDACTED_EMAIL]"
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

function sanitizeAttemptedModels(rawAttempts) {
  if (!Array.isArray(rawAttempts)) return null;
  return rawAttempts
    .filter((attempt) => attempt && typeof attempt === "object" && attempt.model)
    .map((attempt) => {
      const ok = Boolean(attempt.success);
      const rawDur =
        typeof attempt.duration_seconds === "number" &&
        Number.isFinite(attempt.duration_seconds)
          ? Number(attempt.duration_seconds.toFixed(3))
          : null;
      const rawTtft =
        typeof attempt.ttft === "number" && Number.isFinite(attempt.ttft)
          ? Number(attempt.ttft.toFixed(3))
          : null;
      return {
        model: String(attempt.model),
        status: ok ? "ok" : "error",
        ttft_seconds: ok ? rawTtft : null,
        duration_seconds: rawDur,
        error: ok ? null : sanitizeError(attempt.error),
      };
    });
}

function buildE2ELayer(rawLayer, { nowSec }) {
  const intervalSeconds = Number(rawLayer?.interval_seconds) || 3600;
  const lastRunTs = Number(rawLayer?.last_run_timestamp) || 0;
  const ageSeconds =
    lastRunTs > 0 ? Math.max(0, Math.round(nowSec - lastRunTs)) : null;
  // Stale if never run or older than 2x the check interval + 300s E2E execution buffer
  const stale =
    lastRunTs <= 0 || ageSeconds > intervalSeconds * 2 + 300;

  const rawResults = Array.isArray(rawLayer?.results) ? rawLayer.results : [];
  const steps = rawResults.map((item) => {
    const skipped = Boolean(item.skipped);
    const ok = !skipped && Boolean(item.success);
    const rawDur =
      typeof item.duration_seconds === "number" && Number.isFinite(item.duration_seconds)
        ? item.duration_seconds
        : typeof item.ttft === "number" && Number.isFinite(item.ttft)
          ? item.ttft
          : null;
    const durationSeconds = rawDur !== null ? Number(rawDur.toFixed(3)) : null;

    const stepEntry = {
      step: String(item.step || item.model || ""),
      status: skipped ? "skipped" : ok ? "ok" : "error",
      duration_seconds: durationSeconds,
      error: ok || skipped ? null : sanitizeError(item.error),
      consecutive_failures:
        ok || skipped ? 0 : Number(item.consecutive_failures) || 1,
      failing_since: ok || skipped ? null : item.failing_since || null,
    };

    if ("chosen_model" in item) {
      const rawChosen =
        ok && typeof item.chosen_model === "string"
          ? item.chosen_model.trim()
          : "";
      stepEntry.chosen_model = rawChosen || null;
    }

    const stepAttempts = sanitizeAttemptedModels(item.attempted_models);
    if (stepAttempts !== null) {
      stepEntry.attempted_models = stepAttempts;
    }

    return stepEntry;
  });

  const failed = steps.filter((s) => s.status === "error").length;
  const skipped = steps.filter((s) => s.status === "skipped").length;
  const passed = steps.length - failed - skipped;

  const rawTotalDur = rawLayer?.total_duration_seconds;
  const totalDurationSeconds =
    typeof rawTotalDur === "number" && Number.isFinite(rawTotalDur)
      ? Number(rawTotalDur.toFixed(3))
      : null;

  const chatStep = steps.find((s) => s.step === "api_chat_completion");
  const rawLayerChosen =
    typeof rawLayer?.chosen_model === "string"
      ? rawLayer.chosen_model.trim()
      : "";
  const chosenModel =
    chatStep && chatStep.status !== "ok"
      ? null
      : rawLayerChosen || (chatStep && chatStep.chosen_model) || null;
  const layerAttempts =
    sanitizeAttemptedModels(rawLayer?.attempted_models) ||
    (chatStep && Array.isArray(chatStep.attempted_models)
      ? chatStep.attempted_models
      : null);

  const result = {
    last_run_at: rawLayer?.last_run_at || null,
    age_seconds: ageSeconds,
    interval_seconds: intervalSeconds,
    stale,
    check_error: sanitizeCheckError(rawLayer?.check_error),
    total_duration_seconds: totalDurationSeconds,
    chosen_model: chosenModel,
    counts: { total: steps.length, passed, failed, skipped },
    steps,
  };
  if (layerAttempts !== null) {
    result.attempted_models = layerAttempts;
  }
  return result;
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
  const hasPlatformE2e = Boolean(
    rawLayers.platform_e2e && typeof rawLayers.platform_e2e === "object"
  );
  const platformE2e = hasPlatformE2e
    ? buildE2ELayer(rawLayers.platform_e2e, { nowSec })
    : null;

  const totalFailures =
    suppliers.counts.failed +
    router.counts.failed +
    zuplo.counts.failed +
    (platformE2e ? platformE2e.counts.failed : 0);
  const anyCheckError = Boolean(
    suppliers.check_error ||
      router.check_error ||
      zuplo.check_error ||
      (platformE2e && platformE2e.check_error)
  );
  const anyStale = Boolean(
    suppliers.stale ||
      router.stale ||
      zuplo.stale ||
      (platformE2e && platformE2e.stale)
  );

  let overallStatus = "ok";
  if (totalFailures > 0 || anyCheckError) {
    overallStatus = "degraded";
  } else if (anyStale) {
    overallStatus = "stale";
  }

  const diagnosis = buildDiagnosis(suppliers, router, zuplo);

  const stripCounts = ({ counts, ...rest }) => rest;

  const byLayer = {
    suppliers: suppliers.counts,
    router: router.counts,
    zuplo: zuplo.counts,
  };
  const layersOut = {
    suppliers: stripCounts(suppliers),
    router: stripCounts(router),
    zuplo: stripCounts(zuplo),
  };
  if (platformE2e) {
    byLayer.platform_e2e = platformE2e.counts;
    layersOut.platform_e2e = stripCounts(platformE2e);
  }

  return {
    generated_at: new Date(nowSec * 1000).toISOString(),
    overall_status: overallStatus,
    summary: {
      total_failures: totalFailures,
      by_layer: byLayer,
    },
    layers: layersOut,
    diagnosis,
  };
}

export function filterHealthPayload(payload, { failuresOnly = false, sources = null } = {}) {
  const validSources = ["suppliers", "router", "zuplo", "platform_e2e"];
  const selectedSources =
    sources && sources.length > 0
      ? sources.filter((s) => validSources.includes(s))
      : validSources;

  const filteredLayers = {};
  for (const key of selectedSources) {
    const layer = payload.layers?.[key];
    if (!layer) continue;
    if (key === "platform_e2e") {
      filteredLayers[key] = {
        ...layer,
        steps: failuresOnly
          ? (layer.steps || []).filter((s) => s.status === "error")
          : layer.steps || [],
      };
    } else {
      filteredLayers[key] = {
        ...layer,
        models: failuresOnly
          ? (layer.models || []).filter((m) => m.status === "error")
          : layer.models || [],
      };
    }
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
