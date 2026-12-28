import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { shapeHealthPayload, filterHealthPayload } from "./health.js";

describe("shapeHealthPayload platform_e2e multi-model fallback reporting", () => {
  const nowSec = 1798450000;

  it("reports the serving chosen_model and sanitizes failed fallback attempt errors", () => {
    const raw = {
      layers: {
        suppliers: { last_run_timestamp: nowSec - 10, interval_seconds: 300, results: [] },
        publicai_router: { last_run_timestamp: nowSec - 10, interval_seconds: 300, results: [] },
        zuplo: { last_run_timestamp: nowSec - 10, interval_seconds: 3600, results: [] },
        platform_e2e: {
          last_run_timestamp: nowSec - 20,
          last_run_at: "2026-12-28T09:21:14Z",
          interval_seconds: 3600,
          total_duration_seconds: 66.4321,
          chosen_model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
          attempted_models: [
            {
              model: "BSC-LT/ALIA-40b-instruct",
              success: false,
              ttft: null,
              duration_seconds: 26.3812,
              error:
                "HTTP Error 403 for zpka_secret_1234567890 at https://internal.example.com/v1: Invalid or inactive API key",
            },
            {
              model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
              success: true,
              ttft: 2.7891,
              duration_seconds: 2.7891,
              error: null,
            },
          ],
          results: [
            {
              step: "api_chat_completion",
              model: "api_chat_completion",
              success: true,
              skipped: false,
              ttft: 2.7891,
              duration_seconds: 29.1703,
              error: null,
              chosen_model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
              attempted_models: [
                {
                  model: "BSC-LT/ALIA-40b-instruct",
                  success: false,
                  ttft: null,
                  duration_seconds: 26.3812,
                  error:
                    "HTTP Error 403 for zpka_secret_1234567890 at https://internal.example.com/v1: Invalid or inactive API key",
                },
                {
                  model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                  success: true,
                  ttft: 2.7891,
                  duration_seconds: 2.7891,
                  error: null,
                },
              ],
            },
          ],
        },
      },
    };

    const shaped = shapeHealthPayload(raw, nowSec);
    assert.equal(shaped.overall_status, "ok");
    assert.equal(shaped.summary.total_failures, 0);

    const e2e = shaped.layers.platform_e2e;
    assert.equal(e2e.chosen_model, "aisingapore/Gemma-SEA-LION-v4-27B-IT");
    assert.equal(e2e.attempted_models.length, 2);
    assert.equal(e2e.attempted_models[0].model, "BSC-LT/ALIA-40b-instruct");
    assert.equal(e2e.attempted_models[0].status, "error");
    assert.equal(e2e.attempted_models[0].duration_seconds, 26.381);
    assert.doesNotMatch(e2e.attempted_models[0].error, /zpka_secret_1234567890/);
    assert.doesNotMatch(e2e.attempted_models[0].error, /https:\/\/internal\.example\.com/);
    assert.match(e2e.attempted_models[0].error, /Invalid or inactive API key/);
    assert.equal(e2e.attempted_models[1].model, "aisingapore/Gemma-SEA-LION-v4-27B-IT");
    assert.equal(e2e.attempted_models[1].status, "ok");
    assert.equal(e2e.attempted_models[1].ttft_seconds, 2.789);
    assert.equal(e2e.attempted_models[1].error, null);

    const step = e2e.steps[0];
    assert.equal(step.status, "ok");
    assert.equal(step.chosen_model, "aisingapore/Gemma-SEA-LION-v4-27B-IT");
    assert.deepEqual(step.attempted_models, e2e.attempted_models);

    const failuresOnly = filterHealthPayload(shaped, { failuresOnly: true });
    assert.equal(failuresOnly.layers.platform_e2e.steps.length, 0);
  });

  it("reports chosen_model as null and retains all failed attempts when every model fails", () => {
    const raw = {
      layers: {
        suppliers: { last_run_timestamp: nowSec - 10, interval_seconds: 300, results: [] },
        publicai_router: { last_run_timestamp: nowSec - 10, interval_seconds: 300, results: [] },
        zuplo: { last_run_timestamp: nowSec - 10, interval_seconds: 3600, results: [] },
        platform_e2e: {
          last_run_timestamp: nowSec - 20,
          last_run_at: "2026-12-28T09:21:14Z",
          interval_seconds: 3600,
          total_duration_seconds: 120.5,
          // Even if an upstream payload wrongly passed a model name on failure, status API stays honest
          chosen_model: "BSC-LT/ALIA-40b-instruct",
          attempted_models: [
            {
              model: "BSC-LT/ALIA-40b-instruct",
              success: false,
              ttft: null,
              duration_seconds: 26.4,
              error: "HTTP Error 403: Invalid or inactive API key",
            },
            {
              model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
              success: false,
              ttft: null,
              duration_seconds: 30.0,
              error: "Timed out after 30.0s",
            },
          ],
          results: [
            {
              step: "api_chat_completion",
              model: "api_chat_completion",
              success: false,
              skipped: false,
              ttft: null,
              duration_seconds: 56.4,
              error: "All 2 eligible chat models failed: BSC-LT/ALIA-40b-instruct (HTTP Error 403); aisingapore/Gemma-SEA-LION-v4-27B-IT (Timed out after 30.0s)",
              consecutive_failures: 1,
              failing_since: "2026-12-28T09:21:14Z",
              chosen_model: null,
              attempted_models: [
                {
                  model: "BSC-LT/ALIA-40b-instruct",
                  success: false,
                  ttft: null,
                  duration_seconds: 26.4,
                  error: "HTTP Error 403: Invalid or inactive API key",
                },
                {
                  model: "aisingapore/Gemma-SEA-LION-v4-27B-IT",
                  success: false,
                  ttft: null,
                  duration_seconds: 30.0,
                  error: "Timed out after 30.0s",
                },
              ],
            },
          ],
        },
      },
    };

    const shaped = shapeHealthPayload(raw, nowSec);
    assert.equal(shaped.overall_status, "degraded");
    assert.equal(shaped.summary.total_failures, 1);

    const e2e = shaped.layers.platform_e2e;
    assert.equal(e2e.chosen_model, null);
    assert.equal(e2e.attempted_models.length, 2);
    assert.equal(e2e.steps[0].status, "error");
    assert.equal(e2e.steps[0].chosen_model, null);
    assert.equal(e2e.steps[0].attempted_models.length, 2);

    const failuresOnly = filterHealthPayload(shaped, { failuresOnly: true });
    assert.equal(failuresOnly.layers.platform_e2e.steps.length, 1);
    assert.equal(failuresOnly.layers.platform_e2e.steps[0].attempted_models.length, 2);
  });
});
