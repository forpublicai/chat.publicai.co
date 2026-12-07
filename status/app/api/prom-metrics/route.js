import { renderPrometheusMetrics } from "@/lib/telemetry";

export const dynamic = "force-dynamic";

export async function GET() {
  const body = renderPrometheusMetrics();
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "text/plain; version=0.0.4; charset=utf-8",
      "Cache-Control": "no-store, max-age=0",
    },
  });
}
