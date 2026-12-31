import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  normalizeReferrer,
  recordClientEvent,
  recordApiRequest,
  renderPrometheusMetrics,
} from "./telemetry.js";

describe("status telemetry cardinality and input hardening", () => {
  it("buckets arbitrary external referrers to 'external' to prevent Prometheus cardinality explosion", () => {
    assert.equal(normalizeReferrer(""), "direct");
    assert.equal(normalizeReferrer("https://chat.publicai.co/"), "publicai_internal");
    assert.equal(normalizeReferrer("https://www.google.com/search?q=test"), "search");
    assert.equal(normalizeReferrer("https://github.com/forpublicai"), "github");
    assert.equal(normalizeReferrer("https://random-attacker-12345.example.org/foo"), "external");
    assert.equal(normalizeReferrer("https://another-random-99999.evil.test/"), "external");
  });

  it("rejects arbitrary event names and API sources from polluting Prometheus labels", () => {
    recordClientEvent({
      event: "attacker_custom_event_xyz",
      tab: "invalid_tab",
      sessionId: "sess-1",
      userAgent: "Mozilla/5.0",
      referrer: "https://evil-domain-1.example.com",
    });
    recordApiRequest({
      route: "/api/metrics",
      method: "GET",
      status: 200,
      source: "attacker_source_payload_123",
      backend: "attacker_backend",
      cacheStatus: "attacker_cache",
      userAgent: "Mozilla/5.0",
    });

    const prom = renderPrometheusMetrics();
    assert.doesNotMatch(prom, /attacker_custom_event_xyz/);
    assert.doesNotMatch(prom, /attacker_source_payload_123/);
    assert.doesNotMatch(prom, /attacker_backend/);
    assert.doesNotMatch(prom, /evil-domain-1/);
  });
});
