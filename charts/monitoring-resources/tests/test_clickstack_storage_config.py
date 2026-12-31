from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PROD_CH_URL = "http://clickstack-clickhouse-clickhouse-headless.clickstack.svc.cluster.local:8123"


def _load_values(env: str) -> dict:
    path = REPO_ROOT / f"argo/environments/{env}/clickstack-values.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _find_additional_manifest(values: dict, kind: str, name: str) -> dict:
    for manifest in values.get("additionalManifests", []):
        if (
            isinstance(manifest, dict)
            and manifest.get("kind") == kind
            and manifest.get("metadata", {}).get("name") == name
        ):
            return manifest
    raise AssertionError(f"{kind}/{name} not found in additionalManifests")


class TestClickStackStorageConfig(unittest.TestCase):
    def test_pvc_sizing_keeps_prod_and_staging_separate(self) -> None:
        prod = _load_values("prod")
        staging = _load_values("staging")

        prod_storage = prod["clickhouse"]["cluster"]["spec"]["dataVolumeClaimSpec"][
            "resources"
        ]["requests"]["storage"]
        staging_storage = staging["clickhouse"]["cluster"]["spec"][
            "dataVolumeClaimSpec"
        ]["resources"]["requests"]["storage"]

        self.assertEqual(prod_storage, "200Gi")
        self.assertEqual(staging_storage, "50Gi")

    def test_bounded_otel_retention_and_collector_rollout(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                cfg = values["clickstack"]["config"]
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_TABLES_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_LOGS_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_TRACES_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_METRICS_TTL"], "14d")
                self.assertEqual(cfg["HYPERDX_OTEL_EXPORTER_SESSIONS_TTL"], "14d")
                self.assertEqual(
                    cfg["HYPERDX_OTEL_EXPORTER_RECONCILE_TABLE_TTL"], "true"
                )

                annotations = values["otel-collector"].get("podAnnotations", {})
                self.assertIn("clickstack.publicai.co/ttl-config-rev", annotations)

    def test_clickhouse_logger_and_keep_free_space_guardrails(self) -> None:
        expected_reserve = {
            "prod": 2147483648,
            "staging": 1073741824,
        }
        for env, min_bytes in expected_reserve.items():
            with self.subTest(env=env):
                values = _load_values(env)
                settings = values["clickhouse"]["cluster"]["spec"]["settings"]

                logger = settings["logger"]
                self.assertEqual(logger["level"], "warning")
                self.assertIs(logger["logToFile"], False)

                reserve = settings["extraConfig"]["storage_configuration"]["disks"][
                    "default"
                ]["keep_free_space_bytes"]
                self.assertGreaterEqual(reserve, min_bytes)

    def test_metrics_ts_ttl_reconciles_samples_and_tags(self) -> None:
        expected_secrets = {
            "prod": "clickstack-eso-secrets",
            "staging": "clickstack-eso-secrets",
        }
        for env, secret_name in expected_secrets.items():
            with self.subTest(env=env):
                values = _load_values(env)
                cronjob = _find_additional_manifest(
                    values, "CronJob", "clickstack-metrics-ts-ttl"
                )
                self.assertEqual(cronjob["spec"]["schedule"], "15 */6 * * *")
                job_spec = cronjob["spec"]["jobTemplate"]["spec"]
                self.assertEqual(job_spec["activeDeadlineSeconds"], 900)
                pod_annotations = (
                    job_spec["template"].get("metadata", {}).get("annotations", {})
                )
                self.assertEqual(
                    pod_annotations.get("karpenter.sh/do-not-disrupt"), "true"
                )

                container = job_spec["template"]["spec"]["containers"][0]
                env_refs = {
                    item["name"]: item.get("valueFrom", {}).get("secretKeyRef", {})
                    for item in container.get("env", [])
                    if isinstance(item, dict) and "name" in item
                }
                self.assertEqual(
                    env_refs.get("CLICKHOUSE_PASSWORD"),
                    {"name": secret_name, "key": "CLICKHOUSE_PASSWORD"},
                )
                self.assertEqual(
                    env_refs.get("CLICKHOUSE_APP_PASSWORD"),
                    {"name": secret_name, "key": "CLICKHOUSE_APP_PASSWORD"},
                )

                script = container["command"][-1]
                self.assertIn(".inner_id.samples.%", script)
                self.assertIn("MODIFY TTL toDateTime(timestamp) + INTERVAL 14 DAY", script)
                self.assertIn(".inner_id.tags.%", script)
                self.assertIn(
                    "MODIFY TTL toDateTime(coalesce(max_time, toDateTime64('2099-01-01 00:00:00', 3))) + INTERVAL 15 DAY",
                    script,
                )
                # Non-blocking MODIFY TTL (no synchronous wait via alter_sync) and bounded alter_lock wait
                self.assertIn(
                    "materialize_ttl_after_modify = 0, alter_sync = 0, lock_acquire_timeout = 20",
                    script,
                )
                # distributed_ddl_task_timeout does not cap single-replica initiator waits
                self.assertNotIn("distributed_ddl_task_timeout", script)
                # Guarded one-time async MATERIALIZE TTL for existing parts missing TTL info
                self.assertIn("mutations_sync = 0, lock_acquire_timeout = 20", script)
                self.assertIn("FROM system.parts", script)
                self.assertIn(
                    "delete_ttl_info_min = toDateTime(0) AND delete_ttl_info_max = toDateTime(0)",
                    script,
                )
                self.assertIn("FROM system.mutations", script)
                self.assertIn("is_done = 0 AND command LIKE '%MATERIALIZE TTL%'", script)
                # Least-privilege auth split: app reads system.*, otelcollector runs ALTER
                self.assertIn('app:${CLICKHOUSE_APP_PASSWORD}', script)
                self.assertIn('otelcollector:${CLICKHOUSE_PASSWORD}', script)
                # Idempotent pre-check & post-ALTER verification against raw system.tables DDL
                self.assertIn("SELECT create_table_query FROM system.tables", script)
                self.assertIn("FORMAT TSVRaw", script)
                self.assertIn("toDateTime(timestamp) + toIntervalDay(14)", script)
                self.assertIn(
                    "toDateTime(coalesce(max_time, toDateTime64('2099-01-01 00:00:00', 3))) + toIntervalDay(15)",
                    script,
                )
                # Bounded curl timeouts (fit cleanly within activeDeadlineSeconds), full HTTP error visibility
                self.assertIn("READ_MAX_TIME=10", script)
                self.assertIn("ALTER_MAX_TIME=30", script)
                self.assertIn("--connect-timeout 10", script)
                self.assertNotIn("curl -fsS", script)
                self.assertIn("FAILED=1", script)

        # Staging extends the #120 reconciliation script with stale-TTL materialization
        # across day-TTL default.* OTel tables (commit b9e64e3).
        staging_script = _find_additional_manifest(
            _load_values("staging"), "CronJob", "clickstack-metrics-ts-ttl"
        )["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        self.assertIn("validate_table_name()", staging_script)
        self.assertIn("reconcile_otel_stale_ttls()", staging_script)

    def test_metrics_ts_ttl_script_behavior_idempotency_retry_materialize_and_rbac(self) -> None:
        if not shutil.which("curl") or not Path("/bin/sh").exists():
            self.skipTest("curl or /bin/sh unavailable")

        script = _find_additional_manifest(
            _load_values("prod"), "CronJob", "clickstack-metrics-ts-ttl"
        )["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]

        samples_name = ".inner_id.samples.72a7c9b8-b663-408b-9c30-abf9d1bf43a8"
        tags_name = ".inner_id.tags.72a7c9b8-b663-408b-9c30-abf9d1bf43a8"

        state: dict[str, object] = {
            "ddls": {
                samples_name: (
                    f"CREATE TABLE default.`{samples_name}` (`timestamp` DateTime64(3)) "
                    "ENGINE = MergeTree ORDER BY (id, timestamp) "
                    "TTL toDateTime(timestamp) + toIntervalDay(30) "
                    "SETTINGS index_granularity = 32768"
                ),
                tags_name: (
                    f"CREATE TABLE default.`{tags_name}` (`max_time` SimpleAggregateFunction(max, Nullable(DateTime64(3)))) "
                    "ENGINE = AggregatingMergeTree ORDER BY tuple(metric_name, id) "
                    "SETTINGS index_granularity = 8192, allow_dimensions_outside_sorting_key = 1"
                ),
            },
            "missing_parts": {samples_name: 0, tags_name: 10},
            "active_mutations": {samples_name: 0, tags_name: 0},
            "fail_alters": {samples_name: 1},
            "modify_queries": [],
            "materialize_queries": [],
        }

        class _MockClickHouse(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _auth_user(self) -> str:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Basic "):
                    return ""
                decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
                return decoded.split(":", 1)[0]

            def do_POST(self) -> None:
                user = self._auth_user()
                length = int(self.headers.get("Content-Length", "0"))
                sql = self.rfile.read(length).decode("utf-8").strip()
                ddls: dict[str, str] = state["ddls"]  # type: ignore[assignment]
                missing_parts: dict[str, int] = state["missing_parts"]  # type: ignore[assignment]
                active_mutations: dict[str, int] = state["active_mutations"]  # type: ignore[assignment]
                fail_alters: dict[str, int] = state["fail_alters"]  # type: ignore[assignment]
                modify_queries: list[str] = state["modify_queries"]  # type: ignore[assignment]
                materialize_queries: list[str] = state["materialize_queries"]  # type: ignore[assignment]

                # Enforce real ClickHouse grants: only `app` can SELECT system.parts / system.mutations,
                # and only `otelcollector` can ALTER default.* tables.
                if ("FROM system.parts" in sql or "FROM system.mutations" in sql) and user != "app":
                    self._send(403, f"Code: 497. DB::Exception: {user}: Not enough privileges. (ACCESS_DENIED)\n")
                    return
                if sql.startswith("ALTER TABLE") and user != "otelcollector":
                    self._send(403, f"Code: 497. DB::Exception: {user}: Not enough privileges. (ACCESS_DENIED)\n")
                    return

                if sql.startswith("SELECT name FROM system.tables"):
                    if ".inner_id.samples.%" in sql:
                        body = f"{samples_name}\n"
                    elif ".inner_id.tags.%" in sql:
                        body = f"{tags_name}\n"
                    else:
                        body = ""
                    self._send(200, body)
                    return

                m = re.search(r"name = '([^']+)'", sql)
                if sql.startswith("SELECT create_table_query FROM system.tables") and m:
                    self._send(200, ddls.get(m.group(1), "") + "\n")
                    return

                m_tbl = re.search(r"table = '([^']+)'", sql)
                if "FROM system.parts" in sql and m_tbl:
                    self._send(200, f"{missing_parts.get(m_tbl.group(1), 0)}\n")
                    return

                if "FROM system.mutations" in sql and m_tbl:
                    self._send(200, f"{active_mutations.get(m_tbl.group(1), 0)}\n")
                    return

                if sql.startswith("ALTER TABLE default.`"):
                    m_alt = re.match(r"ALTER TABLE default\.`([^`]+)`", sql)
                    tbl = m_alt.group(1) if m_alt else ""
                    if "MATERIALIZE TTL" in sql:
                        materialize_queries.append(sql)
                        active_mutations[tbl] = active_mutations.get(tbl, 0) + 1
                        self._send(200, "0\t0\tOK\t0\t0\n")
                        return

                    modify_queries.append(sql)
                    if fail_alters.get(tbl, 0) > 0:
                        fail_alters[tbl] -= 1
                        self._send(
                            500,
                            f'Code: 473. DB::Exception: Locking attempt for ALTER on "default.`{tbl}`" has timed out! (DEADLOCK_AVOIDED)\n',
                        )
                        return
                    if tbl == samples_name and "INTERVAL 14 DAY" in sql:
                        ddls[tbl] = (
                            f"CREATE TABLE default.`{tbl}` (`timestamp` DateTime64(3)) "
                            "ENGINE = MergeTree ORDER BY (id, timestamp) "
                            "TTL toDateTime(timestamp) + toIntervalDay(14) "
                            "SETTINGS index_granularity = 32768"
                        )
                    elif tbl == tags_name and "INTERVAL 15 DAY" in sql:
                        ddls[tbl] = (
                            f"CREATE TABLE default.`{tbl}` (`max_time` SimpleAggregateFunction(max, Nullable(DateTime64(3)))) "
                            "ENGINE = AggregatingMergeTree ORDER BY tuple(metric_name, id) "
                            "TTL toDateTime(coalesce(max_time, toDateTime64('2099-01-01 00:00:00', 3))) + toIntervalDay(15) "
                            "SETTINGS index_granularity = 8192, allow_dimensions_outside_sorting_key = 1"
                        )
                    self._send(200, "0\t0\tOK\t0\t0\n")
                    return

                self._send(400, f"Unexpected SQL: {sql}\n")

            def _send(self, code: int, body: str) -> None:
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = HTTPServer(("127.0.0.1", 0), _MockClickHouse)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            test_script = script.replace(PROD_CH_URL, f"http://127.0.0.1:{port}").replace(
                "backoff=5", "backoff=0"
            )
            env = {
                **os.environ,
                "CLICKHOUSE_PASSWORD": "test-otel-password",
                "CLICKHOUSE_APP_PASSWORD": "test-app-password",
            }

            # Run 1: transient DEADLOCK_AVOIDED on samples attempt 1 -> retries and reconciles both tables;
            # samples has missing_parts=0 (no MATERIALIZE TTL), tags has missing_parts=10 (queues 1 async MATERIALIZE TTL)
            res1 = subprocess.run(
                ["/bin/sh", "-ecu", test_script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res1.returncode, 0, msg=f"stdout={res1.stdout}\nstderr={res1.stderr}")
            self.assertIn("ClickHouse HTTP 500:", res1.stderr)
            self.assertIn("DEADLOCK_AVOIDED", res1.stderr)
            self.assertIn(f"Verified 14-day TTL on default.`{samples_name}`.", res1.stdout)
            self.assertIn(
                f"All active parts on default.`{samples_name}` already carry TTL info; skipping MATERIALIZE TTL.",
                res1.stdout,
            )
            self.assertIn(f"Verified 15-day TTL on default.`{tags_name}`.", res1.stdout)
            self.assertIn(f"Queued async MATERIALIZE TTL on default.`{tags_name}`.", res1.stdout)

            modify_queries: list[str] = state["modify_queries"]  # type: ignore[assignment]
            materialize_queries: list[str] = state["materialize_queries"]  # type: ignore[assignment]
            self.assertEqual(len(modify_queries), 3)
            for q in modify_queries:
                self.assertIn("materialize_ttl_after_modify = 0", q)
                self.assertIn("alter_sync = 0", q)
                self.assertIn("lock_acquire_timeout = 20", q)
            self.assertEqual(len(materialize_queries), 1)
            self.assertIn(tags_name, materialize_queries[0])
            self.assertIn("mutations_sync = 0, lock_acquire_timeout = 20", materialize_queries[0])

            # Run 2: tags MATERIALIZE TTL still in progress (active_mutations=1, missing_parts=4) -> 0 ALTERs, 0 duplicate mutations
            state["missing_parts"] = {samples_name: 0, tags_name: 4}
            res2 = subprocess.run(
                ["/bin/sh", "-ecu", test_script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res2.returncode, 0, msg=f"stdout={res2.stdout}\nstderr={res2.stderr}")
            self.assertEqual(len(modify_queries), 3)
            self.assertEqual(len(materialize_queries), 1)
            self.assertIn(
                f"MATERIALIZE TTL already in progress on default.`{tags_name}` (4 active part(s) pending); skipping duplicate mutation.",
                res2.stdout,
            )

            # Run 3: steady state after mutation completes (missing_parts=0, active_mutations=0) -> 0 ALTERs, 0 mutations
            state["missing_parts"] = {samples_name: 0, tags_name: 0}
            state["active_mutations"] = {samples_name: 0, tags_name: 0}
            res3 = subprocess.run(
                ["/bin/sh", "-ecu", test_script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res3.returncode, 0, msg=f"stdout={res3.stdout}\nstderr={res3.stderr}")
            self.assertEqual(len(modify_queries), 3)
            self.assertEqual(len(materialize_queries), 1)
            self.assertIn(
                f"14-day TTL already configured on default.`{samples_name}`; skipping ALTER.",
                res3.stdout,
            )
            self.assertIn(
                f"15-day TTL already configured on default.`{tags_name}`; skipping ALTER.",
                res3.stdout,
            )
            self.assertIn(
                f"All active parts on default.`{tags_name}` already carry TTL info; skipping MATERIALIZE TTL.",
                res3.stdout,
            )

            # Run 4: persistent failure on samples must NOT prevent tags TTL + async MATERIALIZE TTL
            ddls: dict[str, str] = state["ddls"]  # type: ignore[assignment]
            ddls[samples_name] = ddls[samples_name].replace("toIntervalDay(14)", "toIntervalDay(30)")
            ddls[tags_name] = ddls[tags_name].replace(
                "TTL toDateTime(coalesce(max_time, toDateTime64('2099-01-01 00:00:00', 3))) + toIntervalDay(15) ",
                "",
            )
            state["missing_parts"] = {samples_name: 5, tags_name: 10}
            state["active_mutations"] = {samples_name: 0, tags_name: 0}
            state["fail_alters"] = {samples_name: 10}
            res4 = subprocess.run(
                ["/bin/sh", "-ecu", test_script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res4.returncode, 1)
            self.assertIn(f"Verified 15-day TTL on default.`{tags_name}`.", res4.stdout)
            self.assertIn(f"Queued async MATERIALIZE TTL on default.`{tags_name}`.", res4.stdout)
            # samples failed Phase 1 so it must NOT trigger MATERIALIZE TTL on samples
            self.assertEqual(len(materialize_queries), 2)
            self.assertIn(tags_name, materialize_queries[1])
            self.assertIn("metrics_ts TTL reconciliation finished with errors.", res4.stderr)
        finally:
            server.shutdown()
            server.server_close()

    def test_check_alerts_uses_eso_secrets_and_disables_ephemeral_otel_metrics(
        self,
    ) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                cronjob = _find_additional_manifest(
                    values, "CronJob", "clickstack-check-alerts"
                )
                container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"][
                    "containers"
                ][0]
                env_from_secrets = [
                    entry.get("secretRef", {}).get("name")
                    for entry in container.get("envFrom", [])
                    if isinstance(entry, dict) and "secretRef" in entry
                ]
                self.assertNotIn("clickstack-secret", env_from_secrets)

                env_list = [
                    item
                    for item in container.get("env", [])
                    if isinstance(item, dict) and "name" in item
                ]
                env_map = {item["name"]: item for item in env_list}
                self.assertEqual(
                    env_map.get("OTEL_METRICS_EXPORTER", {}).get("value"), "none"
                )
                self.assertEqual(
                    env_map.get("MONGODB_PASSWORD", {})
                    .get("valueFrom", {})
                    .get("secretKeyRef"),
                    {"name": "clickstack-eso-secrets", "key": "MONGODB_PASSWORD"},
                )
                self.assertIn(
                    "$(MONGODB_PASSWORD)",
                    env_map.get("MONGO_URI", {}).get("value", ""),
                )
                for item in env_list:
                    secret_name = (
                        item.get("valueFrom", {}).get("secretKeyRef", {}).get("name")
                    )
                    self.assertNotEqual(secret_name, "clickstack-secret")

    def test_clickhouse_init_container_fixes_data_dir_owner_with_guaranteed_qos(
        self,
    ) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                values = _load_values(env)
                cluster_spec = values["clickhouse"]["cluster"]["spec"]
                server_img = cluster_spec["containerTemplate"]["image"]
                expected_image = f"{server_img['repository']}:{server_img['tag']}"

                init_containers = cluster_spec["podTemplate"]["initContainers"]
                fixer = next(
                    c for c in init_containers if c["name"] == "fix-data-dir-owner"
                )
                self.assertEqual(fixer["image"], expected_image)
                self.assertEqual(
                    fixer["command"],
                    [
                        "sh",
                        "-c",
                        "chown 101:101 /var/lib/clickhouse /var/log/clickhouse-server",
                    ],
                )

                sec = fixer["securityContext"]
                self.assertEqual(sec["runAsUser"], 0)
                self.assertEqual(sec["runAsGroup"], 0)
                self.assertIs(sec["runAsNonRoot"], False)
                self.assertIs(sec["allowPrivilegeEscalation"], False)
                self.assertEqual(sec["capabilities"], {"drop": ["ALL"], "add": ["CHOWN"]})

                # Equal CPU/memory requests & limits preserve Guaranteed QoS on ClickHouse pods.
                res = fixer["resources"]
                self.assertEqual(res["requests"], res["limits"])
                self.assertIn("cpu", res["requests"])
                self.assertIn("memory", res["requests"])

                mounts = {
                    (m["name"], m["mountPath"], m["subPath"])
                    for m in fixer["volumeMounts"]
                }
                self.assertEqual(
                    mounts,
                    {
                        (
                            "clickhouse-storage-volume",
                            "/var/lib/clickhouse",
                            "var-lib-clickhouse",
                        ),
                        (
                            "clickhouse-storage-volume",
                            "/var/log/clickhouse-server",
                            "var-log-clickhouse",
                        ),
                    },
                )


if __name__ == "__main__":
    unittest.main()
