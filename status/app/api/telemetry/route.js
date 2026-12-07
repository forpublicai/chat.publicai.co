import { NextResponse } from "next/server";
import { recordClientEvent } from "@/lib/telemetry";

export const dynamic = "force-dynamic";

export async function POST(request) {
  try {
    const userAgent = request.headers.get("user-agent") || "";
    const headerRef = request.headers.get("referer") || "";
    const body = await request.json().catch(() => ({}));

    recordClientEvent({
      event: body.event || "pageview",
      tab: body.tab || "publicai-router",
      sessionId: body.sessionId || "",
      userAgent,
      referrer: body.referrer || headerRef,
      loadMs: typeof body.loadMs === "number" ? body.loadMs : null,
    });

    return NextResponse.json({ ok: true }, { status: 202 });
  } catch {
    return NextResponse.json({ ok: false }, { status: 400 });
  }
}
