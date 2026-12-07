import { headers } from "next/headers";
import { getCachedMetrics, METRICS_REVALIDATE_SECONDS } from "@/lib/metrics";
import { recordApiRequest } from "@/lib/telemetry";
import { StatusDashboard } from "@/components/status-dashboard";

export const revalidate = 300; // 5 minutes ISR cache

export default async function HomePage() {
  const startMs = Date.now();
  const hdrs = await headers();
  const userAgent = hdrs.get("user-agent") || "";
  const initialData = await getCachedMetrics();

  recordApiRequest({
    route: "/",
    method: "GET",
    status: 200,
    durationMs: Date.now() - startMs,
    source: "ssr_home",
    backend: initialData?.backend || "prometheus",
    cacheStatus: "isr",
    userAgent,
  });

  return <StatusDashboard initialData={initialData} />;
}
