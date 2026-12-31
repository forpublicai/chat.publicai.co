import { NextResponse } from "next/server";
import {
  getCachedHealth,
  filterHealthPayload,
  HEALTH_REVALIDATE_SECONDS,
} from "@/lib/health";

export const dynamic = "force-dynamic";

const FORCE_REFRESH_COOLDOWN_MS = 10_000;
let lastForcedHealthRefreshMs = 0;

export async function GET(request) {
  const { searchParams } = new URL(request.url);
  const failuresOnly = searchParams.get("failures_only") === "true";
  const wantsRefresh = searchParams.get("refresh") === "true";
  const nowMs = Date.now();
  let refresh = false;
  if (wantsRefresh && nowMs - lastForcedHealthRefreshMs >= FORCE_REFRESH_COOLDOWN_MS) {
    lastForcedHealthRefreshMs = nowMs;
    refresh = true;
  }
  const sourceParam = searchParams.get("source");
  const sources = sourceParam
    ? sourceParam
        .split(",")
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean)
    : null;

  try {
    const data = await getCachedHealth(refresh);
    const filtered = filterHealthPayload(data, { failuresOnly, sources });

    return NextResponse.json(filtered, {
      headers: {
        "Cache-Control": `public, s-maxage=${HEALTH_REVALIDATE_SECONDS}, stale-while-revalidate=15`,
      },
    });
  } catch (error) {
    console.error("Error in /api/health:", error);
    return NextResponse.json(
      { error: "Health check service unavailable" },
      { status: 503 }
    );
  }
}
