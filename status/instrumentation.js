import { emitOtlpSpan, logStructuredEvent } from "@/lib/telemetry";

export async function register() {
  if (
    process.env.NEXT_RUNTIME === "nodejs" &&
    process.env.NEXT_PHASE !== "phase-production-build"
  ) {
    logStructuredEvent("INFO", "Status Page server initialized", {
      otel_enabled: Boolean(process.env.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT),
      clickstack_promql_configured: Boolean(process.env.CLICKHOUSE_PROMETHEUS_URL),
    });

    // Fire-and-forget pre-warm so the first request to / after pod boot hits a warm cache
    import("@/lib/metrics")
      .then(({ getCachedMetrics }) => getCachedMetrics())
      .catch((err) => {
        logStructuredEvent("ERROR", "Initial metrics cache pre-warm failed", {
          error: err?.message || String(err),
        });
      });
  }
}

export async function onRequestError(err, request, context) {
  const now = Date.now();
  const message = err?.message || String(err);
  logStructuredEvent("ERROR", "Unhandled Next.js request error", {
    path: request?.path || "unknown",
    method: request?.method || "GET",
    route_path: context?.routePath || "unknown",
    route_type: context?.routeType || "unknown",
    error: message,
  });

  emitOtlpSpan({
    name: `error ${request?.method || "GET"} ${context?.routePath || request?.path || "/"}`,
    kind: 1,
    startTimeMs: now - 5,
    endTimeMs: now,
    attributes: {
      "http.method": request?.method || "GET",
      "http.route": context?.routePath || request?.path || "/",
      "next.route_type": context?.routeType || "unknown",
      "error.message": message,
    },
    ok: false,
    errorMessage: message,
  });
}
