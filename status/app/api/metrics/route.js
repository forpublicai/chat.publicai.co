import { NextResponse } from "next/server";
import { getCachedMetrics, METRICS_REVALIDATE_SECONDS } from "@/lib/metrics";
import { recordApiRequest } from "@/lib/telemetry";

export const revalidate = 300;

const ALLOWED_SOURCES = new Set([
  "all",
  "publicai_router",
  "currentai_router",
  "supply_model",
  "supply_supplier",
]);
const ALLOWED_BACKENDS = new Set(["prometheus", "clickstack"]);
const FORCE_REFRESH_COOLDOWN_MS = 60_000;
let lastForcedMetricsRefreshMs = 0;

export async function GET(request) {
  const startMs = Date.now();
  const userAgent = request.headers.get("user-agent") || "";
  const { searchParams } = new URL(request.url);
  const rawSource = (searchParams.get("source") || "all").trim().toLowerCase();
  const source = ALLOWED_SOURCES.has(rawSource) ? rawSource : "invalid";
  const rawBackend = (searchParams.get("backend") || "prometheus").trim().toLowerCase();
  const backend = ALLOWED_BACKENDS.has(rawBackend) ? rawBackend : "prometheus";
  const wantsRefresh = searchParams.get("refresh") === "true";

  if (source === "invalid") {
    return NextResponse.json({ error: "Invalid source parameter" }, { status: 400 });
  }

  // Throttle unauthenticated ?refresh=true requests to prevent PromQL DoS
  let refresh = false;
  if (wantsRefresh && startMs - lastForcedMetricsRefreshMs >= FORCE_REFRESH_COOLDOWN_MS) {
    lastForcedMetricsRefreshMs = startMs;
    refresh = true;
  }

  try {
    const data = await getCachedMetrics(refresh, backend);
    recordApiRequest({
      route: "/api/metrics",
      method: "GET",
      status: 200,
      durationMs: Date.now() - startMs,
      source,
      backend: data?.backend || backend,
      cacheStatus: refresh ? "refresh" : "cache",
      userAgent,
    });

    if (source === "publicai_router") {
      return NextResponse.json(
        { items: data.publicai_router },
        {
          headers: {
            "Cache-Control": `public, s-maxage=${METRICS_REVALIDATE_SECONDS}, stale-while-revalidate=60`,
          },
        }
      );
    }

    if (source === "currentai_router") {
      return NextResponse.json(
        { items: data.currentai_router },
        {
          headers: {
            "Cache-Control": `public, s-maxage=${METRICS_REVALIDATE_SECONDS}, stale-while-revalidate=60`,
          },
        }
      );
    }

    return NextResponse.json(data, {
      headers: {
        "Cache-Control": `public, s-maxage=${METRICS_REVALIDATE_SECONDS}, stale-while-revalidate=60`,
      },
    });
  } catch (error) {
    console.error("Error in /api/metrics:", error);
    recordApiRequest({
      route: "/api/metrics",
      method: "GET",
      status: 500,
      durationMs: Date.now() - startMs,
      source,
      backend,
      cacheStatus: "error",
      userAgent,
      errorMessage: "metrics_upstream_error",
    });
    return NextResponse.json({ error: "Metrics service unavailable" }, { status: 503 });
  }
}
