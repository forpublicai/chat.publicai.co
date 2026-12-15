import { describe, it, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import {
  RANGE_STEP_SECONDS,
  RECENT_STATUS_STEP_SECONDS,
  PROMETHEUS_FETCH_TIMEOUT_MS,
  processMetricData,
  fetchAllMetrics,
  getCachedMetrics,
} from "./metrics.js";

function resetCache() {
  const cache = globalThis.__PUBLICAI_STATUS_METRICS_CACHE__;
  if (cache) {
    for (const key of Object.keys(cache)) {
      cache[key].timestamp = 0;
      cache[key].lastAttemptAt = 0;
      cache[key].data = null;
      cache[key].promise = null;
    }
  }
}

function make30DayWindows(rangeEnd, valueFn) {
  const totalSlots = (30 * 24 * 3600) / RANGE_STEP_SECONDS; // 2880
  const start = rangeEnd - 30 * 24 * 3600 + RANGE_STEP_SECONDS;
  const values = [];
  for (let i = 0; i < totalSlots; i++) {
    const ts = start + i * RANGE_STEP_SECONDS;
    values.push([ts, String(valueFn(i, ts))]);
  }
  return values;
}

describe("processMetricData with avg_over_time(m[15m]) at step=900 and 15m step=300 recent status", () => {
  const rangeEnd = 1797324000; // aligned timestamp

  it("computes exact 30-day uptime and catches a single failed 5-minute check inside a 15m window", () => {
    // 2879 windows = 1.0, 1 window = 2/3 (1 failed 5m check out of 3)
    const windows = make30DayWindows(rangeEnd, (i) => (i === 2879 ? 10 / 15 : 1));
    const items = processMetricData(
      [{ metric: { model: "org/model-a" }, value: [rangeEnd, "1"] }],
      [{ metric: { model: "org/model-a" }, value: [rangeEnd, "0.5"] }],
      [{ metric: { model: "org/model-a" }, values: windows }],
      [{ metric: { model: "org/model-a" }, values: [[rangeEnd, "0.4"], [rangeEnd - 900, "NaN"]] }],
      [
        {
          metric: { model: "org/model-a" },
          values: [
            [rangeEnd - 600, "1"],
            [rangeEnd - 300, "1"],
            [rangeEnd, "1"],
          ],
        },
      ],
      rangeEnd
    );

    assert.equal(items.length, 1);
    const item = items[0];
    // (2879 + 0.6667) / 2880 * 100 = 99.9884% -> 99.99% (identical to 8639/8640 at step=300)
    assert.equal(item.uptimePercentage, "99.99%");
    assert.equal(item.totalCount, 2880);
    assert.equal(item.recordedCount, 2880);
    assert.equal(item.status, "Operational");
    assert.equal(item.isOperational, true);
    assert.equal(item.currentLatency, "~500ms");
    assert.equal(item.avgLatency, "~400ms");

    // 60 visual bars; bars 0..58 are operational, bar 59 caught the single 5m failure -> degraded
    assert.equal(item.historyData.length, 60);
    assert.equal(item.historyData[0].status, "operational");
    assert.equal(item.historyData[0].samplesCount, 48);
    assert.match(item.historyData[0].timestamp, /100\.0% uptime \(48\/48 15m windows fully operational\)/);

    const lastBar = item.historyData[59];
    assert.equal(lastBar.status, "degraded");
    assert.equal(lastBar.samplesCount, 48);
    assert.match(lastBar.timestamp, /99\.3% uptime \(47\/48 15m windows fully operational\)/);
  });

  it("classifies a bar with partial failures in every 15m window as degraded, never falsely down", () => {
    // Bar 59 (indices 2832..2879) has 2/3 passing in every 15m window (min_over_time would be 0 for all 48!)
    const windows = make30DayWindows(rangeEnd, (i) => (i >= 2832 ? 2 / 3 : 1));
    const items = processMetricData(
      [{ metric: { model: "org/model-b" }, value: [rangeEnd, "1"] }],
      [],
      [{ metric: { model: "org/model-b" }, values: windows }],
      [],
      [{ metric: { model: "org/model-b" }, values: [[rangeEnd - 600, "1"], [rangeEnd - 300, "0"], [rangeEnd, "1"]] }],
      rangeEnd
    );

    const lastBar = items[0].historyData[59];
    assert.equal(lastBar.status, "degraded");
    assert.match(lastBar.timestamp, /66\.7% uptime \(0\/48 15m windows fully operational\)/);
  });

  it("classifies a bar as down only when all windows in that bar are 0, and no-data when empty", () => {
    // Only provide bar 59 with all zeros; bars 0..58 have no data
    const bar59Start = rangeEnd - 12 * 3600 + RANGE_STEP_SECONDS;
    const bar59Zeros = [];
    for (let i = 0; i < 48; i++) {
      bar59Zeros.push([bar59Start + i * RANGE_STEP_SECONDS, "0"]);
    }
    const items = processMetricData(
      [{ metric: { model: "org/model-c" }, value: [rangeEnd, "0"] }],
      [],
      [{ metric: { model: "org/model-c" }, values: bar59Zeros }],
      [],
      [{ metric: { model: "org/model-c" }, values: [[rangeEnd - 600, "0"], [rangeEnd - 300, "0"], [rangeEnd, "0"]] }],
      rangeEnd
    );

    assert.equal(items[0].historyData[0].status, "no-data");
    assert.match(items[0].historyData[0].timestamp, /No data recorded/);
    assert.equal(items[0].historyData[59].status, "down");
    assert.match(items[0].historyData[59].timestamp, /0\.0% uptime \(0\/48 15m windows fully operational\)/);
    assert.equal(items[0].status, "Down");
    assert.equal(items[0].isOperational, false);
  });

  it("preserves 5-minute reactivity for current status from recent 15m step=300 samples", () => {
    const windows = make30DayWindows(rangeEnd, () => 1);
    const runStatus = (recentVals) =>
      processMetricData(
        [{ metric: { model: "org/model-d" }, value: [rangeEnd, recentVals.at(-1)] }],
        [],
        [{ metric: { model: "org/model-d" }, values: windows }],
        [],
        [
          {
            metric: { model: "org/model-d" },
            values: recentVals.map((v, idx) => [rangeEnd - (recentVals.length - 1 - idx) * 300, v]),
          },
        ],
        rangeEnd
      )[0];

    // 1 failed 5m check immediately triggers Degraded
    assert.equal(runStatus(["1", "1", "1", "0"]).status, "Degraded");
    // 3 consecutive failed 5m checks (15 min) triggers Down
    assert.equal(runStatus(["1", "0", "0", "0"]).status, "Down");
    // 1 passing 5m check immediately recovers from Down -> Degraded
    assert.equal(runStatus(["0", "0", "0", "1"]).status, "Degraded");
    // 3 consecutive passing 5m checks (15 min) recovers to Operational
    assert.equal(runStatus(["0", "1", "1", "1"]).status, "Operational");
  });

  it("never displays 100.0% or 0.0% in tooltip when a bar is degraded", () => {
    // 47 windows at 1.0, 1 window at 0.99 (avg = 99.979% -> would round to 100.0% if uncapped)
    const windows = make30DayWindows(rangeEnd, (i) => (i === 2879 ? 0.99 : 1));
    const items = processMetricData(
      [{ metric: { model: "org/model-e" }, value: [rangeEnd, "1"] }],
      [],
      [{ metric: { model: "org/model-e" }, values: windows }],
      [],
      [],
      rangeEnd
    );
    assert.equal(items[0].historyData[59].status, "degraded");
    assert.match(items[0].historyData[59].timestamp, /99\.9% uptime/);
  });
});

describe("fetchAllMetrics and getCachedMetrics error propagation and stale-data preservation", () => {
  let server;
  let port;
  let handler;
  let recordedUrls;
  const origEnv = {};

  beforeEach(async () => {
    resetCache();
    recordedUrls = [];
    origEnv.PROMETHEUS_URL = process.env.PROMETHEUS_URL;
    origEnv.PROMETHEUS_FETCH_TIMEOUT_MS = process.env.PROMETHEUS_FETCH_TIMEOUT_MS;
    origEnv.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT = process.env.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT;
    delete process.env.OTEL_EXPORTER_OTLP_HTTP_ENDPOINT;

    server = http.createServer((req, res) => {
      recordedUrls.push(req.url);
      handler(req, res);
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    port = server.address().port;
    process.env.PROMETHEUS_URL = `http://127.0.0.1:${port}`;
  });

  afterEach(async () => {
    await new Promise((resolve) => server.close(resolve));
    for (const [k, v] of Object.entries(origEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    resetCache();
  });

  function healthyPrometheusHandler(req, res) {
    const parsed = new URL(req.url, `http://127.0.0.1:${port}`);
    const query = parsed.searchParams.get("query") || "";
    const now = Math.floor(Date.now() / 1000);

    res.writeHead(200, { "Content-Type": "application/json" });
    if (parsed.pathname === "/api/v1/query") {
      if (query.startsWith("currentai_router_")) {
        res.end(JSON.stringify({ status: "success", data: { resultType: "vector", result: [] } }));
        return;
      }
      if (query.endsWith("_test_success")) {
        const model = query.startsWith("suppliers_") ? "org/m1:sup1" : "org/m1";
        res.end(
          JSON.stringify({
            status: "success",
            data: { resultType: "vector", result: [{ metric: { model }, value: [now, "1"] }] },
          })
        );
        return;
      }
      const model = query.startsWith("suppliers_") ? "org/m1:sup1" : "org/m1";
      res.end(
        JSON.stringify({
          status: "success",
          data: { resultType: "vector", result: [{ metric: { model }, value: [now, "0.25"] }] },
        })
      );
      return;
    }

    if (parsed.pathname === "/api/v1/query_range") {
      const start = Number(parsed.searchParams.get("start"));
      const end = Number(parsed.searchParams.get("end"));
      const step = Number(parsed.searchParams.get("step"));
      const model = query.includes("suppliers_") ? "org/m1:sup1" : "org/m1";
      const val = query.includes("_ttft_seconds") ? "0.25" : "1";
      const values = [];
      for (let t = start; t <= end; t += step) {
        values.push([t, val]);
      }
      res.end(
        JSON.stringify({
          status: "success",
          data: { resultType: "matrix", result: [{ metric: { model }, values }] },
        })
      );
      return;
    }

    res.writeHead(404);
    res.end();
  }

  it("issues avg_over_time[15m] at step=900, recent status at step=300, and skips empty currentai_router range queries", async () => {
    handler = healthyPrometheusHandler;
    const data = await fetchAllMetrics("prometheus");

    assert.equal(data.publicai_router.length, 1);
    assert.equal(data.publicai_router[0].uptimePercentage, "100.00%");
    assert.equal(data.publicai_router[0].status, "Operational");
    assert.equal(data.currentai_router.length, 0);
    assert.equal(data.supply_model.length, 1);
    assert.equal(data.supply_model[0].uptimePercentage, "100.00%");

    const rangeUrls = recordedUrls
      .filter((u) => u.startsWith("/api/v1/query_range"))
      .map((u) => new URL(u, `http://127.0.0.1:${port}`));

    // Exactly 6 range queries: 3 for publicai_router + 3 for suppliers, 0 for currentai_router
    assert.equal(rangeUrls.length, 6);
    assert.equal(
      rangeUrls.some((u) => (u.searchParams.get("query") || "").includes("currentai_router")),
      false
    );

    const avgQueries = rangeUrls.filter((u) =>
      (u.searchParams.get("query") || "").startsWith("avg_over_time(")
    );
    assert.equal(avgQueries.length, 2);
    for (const u of avgQueries) {
      assert.equal(Number(u.searchParams.get("step")), RANGE_STEP_SECONDS);
    }

    const recentQueries = rangeUrls.filter(
      (u) => Number(u.searchParams.get("step")) === RECENT_STATUS_STEP_SECONDS
    );
    assert.equal(recentQueries.length, 2);
    for (const u of recentQueries) {
      assert.equal(Number(u.searchParams.get("end")) - Number(u.searchParams.get("start")), 900);
    }
  });

  it("propagates HTTP 503 errors on range queries and preserves last good cached data instead of blanking models", async () => {
    handler = healthyPrometheusHandler;
    const initial = await getCachedMetrics(true, "prometheus");
    assert.equal(initial.publicai_router[0].uptimePercentage, "100.00%");

    // Simulate a failing range query while instant queries still succeed
    handler = (req, res) => {
      if (req.url.startsWith("/api/v1/query_range")) {
        res.writeHead(503, { "Content-Type": "text/plain" });
        res.end("Service Unavailable");
        return;
      }
      healthyPrometheusHandler(req, res);
    };

    await assert.rejects(() => fetchAllMetrics("prometheus"), /HTTP 503/);

    // Force refresh via getCachedMetrics must fall back to the previous healthy cached snapshot
    const fallback = await getCachedMetrics(true, "prometheus");
    assert.equal(fallback.fetchedAt, initial.fetchedAt);
    assert.equal(fallback.publicai_router[0].uptimePercentage, "100.00%");
    assert.equal(fallback.publicai_router[0].historyData[59].status, "operational");
  });

  it("propagates timeouts and preserves stale cached data rather than caching 0.00%", async () => {
    assert.ok(PROMETHEUS_FETCH_TIMEOUT_MS >= 30000);
    handler = healthyPrometheusHandler;
    const initial = await getCachedMetrics(true, "prometheus");
    assert.equal(initial.publicai_router[0].uptimePercentage, "100.00%");

    // Configure short timeout and hang range queries past it
    process.env.PROMETHEUS_FETCH_TIMEOUT_MS = "120";
    const pendingTimers = [];
    handler = (req, res) => {
      if (req.url.startsWith("/api/v1/query_range")) {
        const t = setTimeout(() => {
          if (!res.writableEnded) {
            res.writeHead(200, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ status: "success", data: { result: [] } }));
          }
        }, 500);
        t.unref();
        pendingTimers.push(t);
        return;
      }
      healthyPrometheusHandler(req, res);
    };

    const afterTimeout = await getCachedMetrics(true, "prometheus");
    for (const t of pendingTimers) clearTimeout(t);
    assert.equal(afterTimeout.fetchedAt, initial.fetchedAt);
    assert.equal(afterTimeout.publicai_router[0].uptimePercentage, "100.00%");
  });

  it("rejects Prometheus status=error payloads instead of silently returning empty arrays", async () => {
    handler = (req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "error", errorType: "timeout", error: "query timed out in expression evaluation" }));
    };

    await assert.rejects(() => fetchAllMetrics("prometheus"), /invalid response.*query timed out/);
    // Allow sibling parallel fetches from Promise.all to finish cleanly before server.close()
    await new Promise((r) => setTimeout(r, 20));
  });

  it("serves warm data immediately on stale-while-revalidate and backs off after a failed refresh", async () => {
    handler = healthyPrometheusHandler;
    const initial = await getCachedMetrics(true, "prometheus");
    assert.equal(initial.publicai_router.length, 1);

    // Expire the cache timestamp and lastAttemptAt so stale-while-revalidate triggers a background refresh
    const slot = globalThis.__PUBLICAI_STATUS_METRICS_CACHE__.prometheus;
    slot.timestamp = Date.now() - 400_000;
    slot.lastAttemptAt = Date.now() - 60_000;

    let failCount = 0;
    handler = (req, res) => {
      failCount++;
      res.writeHead(503, { "Content-Type": "text/plain" });
      res.end("upstream down");
    };

    // Must return warm data immediately without blocking
    const swrResult = await getCachedMetrics(false, "prometheus");
    assert.equal(swrResult.fetchedAt, initial.fetchedAt);
    assert.ok(slot.promise, "expected background refresh promise to start");
    await slot.promise;

    // Cache must still hold the previous healthy snapshot, and immediate repeat call must respect retry backoff
    const callsAfterFailure = failCount;
    assert.ok(callsAfterFailure > 0);
    const secondCall = await getCachedMetrics(false, "prometheus");
    assert.equal(secondCall.fetchedAt, initial.fetchedAt);
    assert.equal(slot.promise, null, "retry backoff should prevent immediate re-fetch after failure");
    assert.equal(failCount, callsAfterFailure);
  });
});
