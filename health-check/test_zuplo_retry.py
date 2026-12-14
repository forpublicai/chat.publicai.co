from __future__ import annotations

import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import main as hc_main  # noqa: E402


def _completed_proc(payload: dict, returncode: int = 0) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        stdout=json.dumps(payload),
        stderr="",
        returncode=returncode,
    )


class ZuploRetryUnitTests(unittest.TestCase):
    def setUp(self):
        hc_main.zuplo_results = []
        hc_main.zuplo_last_run_timestamp = 0.0
        hc_main.zuplo_last_error = None
        hc_main.failure_streaks["zuplo"] = {}

    def test_is_http_5xx_error_detection(self):
        self.assertTrue(
            hc_main.is_http_5xx_error(
                [],
                "Error listing models: HTTP Error 502: Bad Gateway - Details: error code: 502\n",
            )
        )
        self.assertTrue(
            hc_main.is_http_5xx_error(
                [{"model": "m1", "success": False, "error": "HTTP Error 503: Service Unavailable"}],
                None,
            )
        )
        self.assertTrue(
            hc_main.is_http_5xx_error(
                [],
                "Error listing models: HTTP Error 504: Gateway Timeout",
            )
        )
        self.assertTrue(
            hc_main.is_http_5xx_error(
                [],
                "Error listing models: HTTP Error 524: A Timeout Occurred",
            )
        )

        # Non-5xx errors should not trigger 5xx retries
        self.assertFalse(hc_main.is_http_5xx_error([], None))
        self.assertFalse(
            hc_main.is_http_5xx_error(
                [],
                "Error listing models: HTTP Error 401: Unauthorized",
            )
        )
        self.assertFalse(
            hc_main.is_http_5xx_error(
                [{"model": "m1", "success": False, "error": "HTTP Error 429: Too Many Requests"}],
                "1 model(s) failed testing: m1: HTTP Error 429: Too Many Requests",
            )
        )
        self.assertFalse(
            hc_main.is_http_5xx_error(
                [],
                "Error listing models: Exception: TimeoutError - The read operation timed out",
            )
        )
        self.assertFalse(
            hc_main.is_http_5xx_error(
                [{"model": "m1", "success": True, "error": None}],
                None,
            )
        )

    def test_no_retry_on_initial_success(self):
        ok_payload = {
            "success": True,
            "error": None,
            "results": [{"model": "swiss-ai/apertus-8b-instruct", "success": True, "ttft": 0.4, "error": None}],
        }
        sleeps = []
        with mock.patch.object(hc_main.subprocess, "run", return_value=_completed_proc(ok_payload)) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(sleeps, [])
        self.assertIsNone(hc_main.zuplo_last_error)
        self.assertEqual(len(hc_main.zuplo_results), 1)

    def test_retries_after_5_min_and_recovers_on_first_retry(self):
        err_502 = {
            "success": False,
            "error": {
                "message": "Error listing models: HTTP Error 502: Bad Gateway - Details: error code: 502\n",
                "code": "LIST_MODELS_FAILED",
            },
            "results": [],
        }
        ok_payload = {
            "success": True,
            "error": None,
            "results": [{"model": "swiss-ai/apertus-8b-instruct", "success": True, "ttft": 0.5, "error": None}],
        }
        sleeps = []
        with mock.patch.object(
            hc_main.subprocess,
            "run",
            side_effect=[_completed_proc(err_502, 1), _completed_proc(ok_payload, 0)],
        ) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps, [300.0])
        self.assertIsNone(hc_main.zuplo_last_error)
        self.assertEqual(len(hc_main.zuplo_results), 1)
        self.assertTrue(hc_main.zuplo_results[0]["success"])

    def test_retries_exactly_three_times_on_persistent_5xx(self):
        err_502 = {
            "success": False,
            "error": {
                "message": "Error listing models: HTTP Error 502: Bad Gateway - Details: error code: 502\n",
                "code": "LIST_MODELS_FAILED",
            },
            "results": [],
        }
        sleeps = []
        with mock.patch.object(
            hc_main.subprocess,
            "run",
            side_effect=[_completed_proc(err_502, 1)] * 5,
        ) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        # 1 initial run + 3 retries = 4 total attempts, 3 sleeps of 5 minutes (300s)
        self.assertEqual(mock_run.call_count, 4)
        self.assertEqual(sleeps, [300.0, 300.0, 300.0])
        self.assertIn("HTTP Error 502", hc_main.zuplo_last_error)
        self.assertEqual(hc_main.zuplo_results, [])

    def test_retries_on_per_model_5xx_and_stops_when_recovered(self):
        err_503 = {
            "success": False,
            "error": {
                "message": "1 model(s) failed testing: m1: HTTP Error 503: Service Unavailable",
                "code": "MODEL_TESTS_FAILED",
            },
            "results": [
                {"model": "m1", "success": False, "ttft": None, "error": "HTTP Error 503: Service Unavailable"},
                {"model": "m2", "success": True, "ttft": 0.3, "error": None},
            ],
        }
        ok_payload = {
            "success": True,
            "error": None,
            "results": [
                {"model": "m1", "success": True, "ttft": 0.4, "error": None},
                {"model": "m2", "success": True, "ttft": 0.3, "error": None},
            ],
        }
        sleeps = []
        with mock.patch.object(
            hc_main.subprocess,
            "run",
            side_effect=[
                _completed_proc(err_503, 1),
                _completed_proc(err_503, 1),
                _completed_proc(ok_payload, 0),
            ],
        ) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(sleeps, [300.0, 300.0])
        self.assertIsNone(hc_main.zuplo_last_error)

    def test_no_retry_on_non_5xx_error(self):
        err_401 = {
            "success": False,
            "error": {
                "message": "Error listing models: HTTP Error 401: Unauthorized",
                "code": "LIST_MODELS_FAILED",
            },
            "results": [],
        }
        sleeps = []
        with mock.patch.object(hc_main.subprocess, "run", return_value=_completed_proc(err_401, 1)) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(sleeps, [])
        self.assertIn("HTTP Error 401", hc_main.zuplo_last_error)

    def test_stops_retrying_if_retry_returns_non_5xx(self):
        err_502 = {
            "success": False,
            "error": {
                "message": "Error listing models: HTTP Error 502: Bad Gateway",
                "code": "LIST_MODELS_FAILED",
            },
            "results": [],
        }
        err_403 = {
            "success": False,
            "error": {
                "message": "Error listing models: HTTP Error 403: Forbidden",
                "code": "LIST_MODELS_FAILED",
            },
            "results": [],
        }
        sleeps = []
        with mock.patch.object(
            hc_main.subprocess,
            "run",
            side_effect=[_completed_proc(err_502, 1), _completed_proc(err_403, 1)],
        ) as mock_run:
            hc_main.run_zuplo_check(sleep_fn=sleeps.append)

        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps, [300.0])
        self.assertIn("HTTP Error 403", hc_main.zuplo_last_error)


if __name__ == "__main__":
    unittest.main()
