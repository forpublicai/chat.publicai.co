import { NextResponse } from "next/server";
import { getCachedMetrics, METRICS_REVALIDATE_SECONDS } from "@/lib/metrics";
import { recordApiRequest } from "@/lib/telemetry";

export const revalidate = 300;

export async function GET(request) {
  const startMs = Date.now();
  const userAgent = request.headers.get("user-agent") || "";
  const { searchParams } = new URL(request.url);
  const source = searchParams.get("source") || "all";
  const backend = searchParams.get("backend") || "prometheus";
  const refresh = searchParams.get("refresh") === "true";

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
      errorMessage: error.message,
    });
    return NextResponse.json({ error: error.message }, { status: 500 });
  }
}
