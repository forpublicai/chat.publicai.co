#!/usr/bin/env python3
"""Regression tests for Option A secret redaction guardrails (PG triggers + S3 upload proxy)."""

import ast
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CHAT_CHART = REPO_ROOT / "charts" / "chat"
SYNC_SCRIPT = CHAT_CHART / "scripts" / "sync-openwebui-config.py"
PROXY_SCRIPT = CHAT_CHART / "scripts" / "secret-redaction-proxy.py"


def render_chat_chart(
    env_values_relpath: str, extra_args: list[str] | None = None
) -> list[dict]:
    cmd = [
        "helm",
        "template",
        "chat",
        str(CHAT_CHART),
        "-f",
        str(CHAT_CHART / "values.yaml"),
        "-f",
        str(REPO_ROOT / env_values_relpath),
        *(extra_args or []),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


def find_resource(docs: list[dict], kind: str, name: str) -> dict | None:
    return next(
        (
            doc
            for doc in docs
            if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
        ),
        None,
    )


def load_proxy_module():
    """Import secret-redaction-proxy.py even if optional runtime deps are absent locally."""
    stub_modules = {}
    for mod_name in ("httpx", "uvicorn", "starlette", "starlette.datastructures", "starlette.requests", "websockets", "websockets.exceptions"):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            if mod_name == "starlette.datastructures":
                stub.UploadFile = object
            elif mod_name == "starlette.requests":
                stub.Request = object
            elif mod_name == "websockets.exceptions":
                stub.ConnectionClosed = Exception
            stub_modules[mod_name] = stub

    with mock.patch.dict(sys.modules, stub_modules):
        spec = importlib.util.spec_from_file_location("secret_redaction_proxy", PROXY_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


def load_sync_module():
    stub_psycopg2 = types.ModuleType("psycopg2")
    stub_extras = types.ModuleType("psycopg2.extras")
    stub_extras.Json = lambda x: x
    stub_psycopg2.extras = stub_extras
    with mock.patch.dict(
        sys.modules,
        {"psycopg2": stub_psycopg2, "psycopg2.extras": stub_extras},
    ):
        spec = importlib.util.spec_from_file_location("sync_openwebui_config", SYNC_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class TestSecretRedactionPatterns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proxy = load_proxy_module()

    def test_masks_all_major_provider_keys(self):
        # Assemble synthetic test tokens dynamically so GitHub Push Protection does not
        # flag test fixtures as real secrets.
        cases = [
            (
                "openai_proj",
                "OPENAI_API_KEY=" + "sk-" + "proj-" + "K1234567890abcdef1234567890abcdef12345678904fMA",
                "OPENAI_API_KEY=sk-proj-********4fMA",
            ),
            (
                "anthropic",
                "key = '" + "sk-" + "ant-api03-" + "1234567890abcdef1234567890abcdef1234567890YgAA'",
                "key = 'sk-ant-a********YgAA'",
            ),
            (
                "deepseek",
                "DEEPSEEK_API_KEY=" + "sk-" + "3d476" + "1234567890abcdef1234569269",
                "DEEPSEEK_API_KEY=sk-3d476********9269",
            ),
            (
                "google_gemini",
                'const apiKey = "' + "AIza" + "SyAB" + '1234567890abcdefghijk123456LDP8";',
                'const apiKey = "AIzaSyAB********LDP8";',
            ),
            (
                "aws_key",
                "aws_access_key_id = " + "AKIA" + "IOSFODNN7EXAMPLE",
                "aws_access_key_id = AKIAIO********MPLE",
            ),
            (
                "azure_secret",
                "EuR" + "8Q~" + "1234567890abcdef1234567890abcdgde9",
                "EuR8Q~********gde9",
            ),
            (
                "github_classic",
                "token: " + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyzABCD",
                "token: ghp_12********ABCD",
            ),
            (
                "github_pat",
                "github_" + "pat_" + "11ABCDEF0123456789abcdefghijklmnopqrstuvwxyzWXYZ",
                "github_p********WXYZ",
            ),
            (
                "gitlab",
                "glpat" + "-" + "1234567890abcdef123456WXYZ",
                "glpat-12********WXYZ",
            ),
            (
                "stripe",
                "sk_" + "live_" + "51H1234567890abcdefghijklmnop9876",
                "sk_live_********9876",
            ),
            (
                "slack",
                "xox" + "b-" + "123456789012-1234567890123-abcdefghijklmnopQRST",
                "xoxb-12********QRST",
            ),
            (
                "groq",
                "GROQ_API_KEY=" + "gsk_" + "5k1234567890abcdef1234567890abcdef1234567890abcdefuOMh",
                "GROQ_API_KEY=gsk_5k********uOMh",
            ),
            (
                "postman_legacy",
                "POSTMAN_API_KEY=" + "POSTMAN_" + "1234567890abcdef1234567890abcdef34bd",
                "POSTMAN_API_KEY=POSTMAN_********34bd",
            ),
            (
                "telegram",
                "TELEGRAM_BOT_TOKEN=" + "8330391234" + ":" + "AAH1234567890abcdefghijklmno123CmwI",
                "TELEGRAM_BOT_TOKEN=833039********CmwI",
            ),
            (
                "binance_env",
                "BINANCE_API_KEY=wFBkbm" + "1234567890abcdef1234567890abcdef1234567890abcdef1234PjnH\n"
                "BINANCE_API_SECRET=Q0Evx8" + "1234567890abcdef1234567890abcdef1234567890abcdef1234ApSo",
                "BINANCE_API_KEY=wFBkbm********PjnH\n"
                "BINANCE_API_SECRET=Q0Evx8********ApSo",
            ),
        ]
        for label, raw, expected in cases:
            with self.subTest(label=label):
                redacted, count = self.proxy.redact_secrets_text(raw)
                self.assertGreaterEqual(count, 1)
                self.assertEqual(redacted, expected)
                # Idempotent on second pass
                redacted2, count2 = self.proxy.redact_secrets_text(redacted)
                self.assertEqual(redacted2, redacted)
                self.assertEqual(count2, 0)

    def test_masks_pem_private_keys(self):
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEAnotarealkeybody1234567890\n"
            "-----END RSA PRIVATE KEY-----"
        )
        redacted, count = self.proxy.redact_secrets_text(pem)
        self.assertEqual(count, 1)
        self.assertIn("REDACTED_PRIVATE_KEY", redacted)
        self.assertNotIn("MIIEpAIBAAKCAQEA", redacted)

    def test_avoids_false_positives_on_normal_text_and_placeholders(self):
        safe_inputs = [
            "Hello! Can you help me debug a Python script?",
            "user_id = c14d934e-bd14-495d-bc6f-6570c01f45e1",
            "OPENAI_API_KEY=your_openai_api_key_placeholder_here",
            "SUPABASE_ANON_KEY=dummykey_replace_me_in_production_please",
            "https://chat.publicai.co/api/v1/chats/a8b17157-8fb9-48b0-bc1d-014b0500c989",
            "Already masked: AIzaSyAB********LDP8 and sk-proj-********4fMA",
        ]
        for txt in safe_inputs:
            with self.subTest(txt=txt):
                out, count = self.proxy.redact_secrets_text(txt)
                self.assertEqual(out, txt)
                self.assertEqual(count, 0)

    def test_redacts_zip_entries_preserving_archive_integrity(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "project/.env.local",
                "OPENAI_API_KEY=" + "sk-" + "proj-" + "K1234567890abcdef1234567890abcdef4fMA\n",
            )
            zf.writestr("project/logo.bin", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            zf.writestr("project/README.md", "# Safe readme\n")

        sanitized, hits = self.proxy.redact_uploaded_bytes("bundle.zip", buf.getvalue())
        self.assertEqual(hits, 1)
        out_zf = zipfile.ZipFile(io.BytesIO(sanitized), "r")
        self.assertIsNone(out_zf.testzip())
        self.assertEqual(
            out_zf.read("project/.env.local").decode("utf-8"),
            "OPENAI_API_KEY=sk-proj-********4fMA\n",
        )
        self.assertEqual(out_zf.read("project/logo.bin"), b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        self.assertEqual(out_zf.read("project/README.md").decode("utf-8"), "# Safe readme\n")

    def test_leaves_binary_files_untouched(self):
        raw = b"\x00\x01\x02" + b"AIza" + b"SyAB1234567890abcdefghijk123456LDP8\xff\xfe"
        sanitized, hits = self.proxy.redact_uploaded_bytes("ledger.bt.co.btdb.passwd", raw)
        self.assertEqual(sanitized, raw)
        self.assertEqual(hits, 0)


class TestSyncConfigSecretTriggers(unittest.TestCase):
    def test_installs_and_disables_triggers_idempotently(self):
        mod = load_sync_module()
        executed: list[str] = []

        class FakeCursor:
            def execute(self, sql, params=None):
                executed.append(sql)

            def fetchone(self):
                return (True,)

        count_on = mod._sync_secret_redaction_triggers(FakeCursor(), enabled=True)
        self.assertEqual(count_on, len(mod.SECRET_REDACTION_TRIGGER_SPECS))
        self.assertTrue(any("publicai_redact_secrets_text" in s for s in executed))
        self.assertTrue(any("CREATE TRIGGER trg_publicai_redact_chat_message" in s for s in executed))

        executed.clear()
        count_off = mod._sync_secret_redaction_triggers(FakeCursor(), enabled=False)
        self.assertEqual(count_off, len(mod.SECRET_REDACTION_TRIGGER_SPECS))
        self.assertTrue(any("DROP TRIGGER IF EXISTS trg_publicai_redact_chat_message" in s for s in executed))
        self.assertTrue(any("DROP FUNCTION IF EXISTS publicai_redact_secrets_text" in s for s in executed))

    def test_sql_contains_no_non_greedy_quantifiers_in_env_assignment_regex(self):
        tree = ast.parse(SYNC_SCRIPT.read_text(encoding="utf-8"))
        sql_text = ""
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "SECRET_REDACTION_HELPER_FUNCTIONS_SQL"
                for t in node.targets
            ):
                sql_text = ast.literal_eval(node.value)
        self.assertTrue(sql_text)
        # PostgreSQL ARE turns the entire regex non-greedy if *? appears anywhere in it.
        self.assertNotIn("[A-Z0-9_]*?", sql_text)


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestSecretRedactionHelmRendering(unittest.TestCase):
    ENV_FILES = [
        "argo/environments/staging/chat-values.yaml",
        "argo/environments/prod/chat-values.yaml",
    ]

    def test_enabled_by_default_in_staging_and_prod(self):
        for env_file in self.ENV_FILES:
            with self.subTest(env=env_file):
                docs = render_chat_chart(env_file)

                # 1. ConfigMap with proxy script exists
                cm = find_resource(docs, "ConfigMap", "chat-secret-redaction-proxy")
                self.assertIsNotNone(cm)
                self.assertIn("secret-redaction-proxy.py", cm["data"])

                # 2. Deployment has both openwebui and secret-redaction-proxy containers
                dep = find_resource(docs, "Deployment", "openwebui")
                self.assertIsNotNone(dep)
                containers = dep["spec"]["template"]["spec"]["containers"]
                self.assertEqual(containers[0]["name"], "openwebui")
                proxy_c = next((c for c in containers if c["name"] == "secret-redaction-proxy"), None)
                self.assertIsNotNone(proxy_c)
                self.assertEqual(proxy_c["ports"][0]["containerPort"], 8081)
                self.assertEqual(proxy_c["readinessProbe"]["httpGet"]["path"], "/_proxy/ready")

                # 3. Service routes to proxy port 8081
                svc = find_resource(docs, "Service", "openwebui-service")
                self.assertIsNotNone(svc)
                self.assertEqual(svc["spec"]["ports"][0]["port"], 8080)
                self.assertEqual(svc["spec"]["ports"][0]["targetPort"], 8081)

                # 4. config-syncer enables DB triggers
                job = find_resource(docs, "Job", "chat-config-syncer")
                self.assertIsNotNone(job)
                env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(env.get("ENABLE_SECRET_REDACTION_TRIGGERS"), "true")

                # 5. All numeric REDACTION_PROXY_* env vars render as plain integers (never Go float64 scientific notation)
                proxy_c = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "secret-redaction-proxy")
                proxy_env = {e["name"]: e.get("value") for e in proxy_c["env"]}
                for var, expected in [
                    ("REDACTION_PROXY_UPSTREAM_PORT", "8080"),
                    ("REDACTION_PROXY_LISTEN_PORT", "8081"),
                    ("REDACTION_PROXY_MAX_SCAN_BYTES", "52428800"),
                    ("REDACTION_PROXY_MAX_ZIP_UNCOMPRESSED_BYTES", "104857600"),
                    ("REDACTION_PROXY_MAX_ZIP_ENTRIES", "10000"),
                    ("REDACTION_PROXY_TRIPWIRE_ENABLED", "true"),
                ]:
                    raw_val = proxy_env.get(var)
                    self.assertEqual(raw_val, expected, f"{var} rendered as {raw_val!r} instead of {expected!r}")
                    if var != "REDACTION_PROXY_TRIPWIRE_ENABLED":
                        self.assertTrue(raw_val.isdigit(), f"{var} must be plain digits, got {raw_val!r}")

                # 6. Sidecar receives WEBUI_SECRET_KEY and DATABASE_URL via secretKeyRef (for tripwire)
                secret_refs = {
                    e["name"]: e["valueFrom"]["secretKeyRef"]["key"]
                    for e in proxy_c["env"]
                    if "valueFrom" in e and "secretKeyRef" in e["valueFrom"]
                }
                self.assertEqual(secret_refs.get("WEBUI_SECRET_KEY"), "WEBUI_SECRET_KEY")
                self.assertEqual(secret_refs.get("DATABASE_URL"), "DATABASE_URL")

    def test_tripwire_can_be_disabled_independently(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=["--set", "open-webui.app.secretRedaction.tripwireEnabled=false"],
        )
        dep = find_resource(docs, "Deployment", "openwebui")
        proxy_c = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "secret-redaction-proxy")
        proxy_env = {e["name"]: e.get("value") for e in proxy_c["env"]}
        self.assertEqual(proxy_env.get("REDACTION_PROXY_TRIPWIRE_ENABLED"), "false")

    def test_parse_env_int_handles_scientific_notation_and_plain_ints(self):
        proxy = load_proxy_module()
        with mock.patch.dict(os.environ, {"REDACTION_PROXY_TEST_INT": "5.24288e+07"}):
            self.assertEqual(proxy._parse_env_int("REDACTION_PROXY_TEST_INT", 1), 52428800)
        with mock.patch.dict(os.environ, {"REDACTION_PROXY_TEST_INT": "104857600"}):
            self.assertEqual(proxy._parse_env_int("REDACTION_PROXY_TEST_INT", 1), 104857600)
        with mock.patch.dict(os.environ, {"REDACTION_PROXY_TEST_INT": "3.14"}):
            with self.assertRaises(ValueError):
                proxy._parse_env_int("REDACTION_PROXY_TEST_INT", 1)

    def test_can_be_cleanly_disabled_via_values(self):
        docs = render_chat_chart(
            "argo/environments/prod/chat-values.yaml",
            extra_args=[
                "--set",
                "open-webui.app.secretRedaction.uploadProxyEnabled=false",
                "--set",
                "open-webui.app.secretRedaction.dbTriggersEnabled=false",
            ],
        )
        self.assertIsNone(find_resource(docs, "ConfigMap", "chat-secret-redaction-proxy"))
        dep = find_resource(docs, "Deployment", "openwebui")
        names = [c["name"] for c in dep["spec"]["template"]["spec"]["containers"]]
        self.assertEqual(names, ["openwebui"])
        svc = find_resource(docs, "Service", "openwebui-service")
        self.assertEqual(svc["spec"]["ports"][0]["targetPort"], 8080)
        job = find_resource(docs, "Job", "chat-config-syncer")
        env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env.get("ENABLE_SECRET_REDACTION_TRIGGERS"), "false")


class TestSecurityTripwire(unittest.TestCase):
    def test_tripwire_matches_probe_mutations_and_ignores_normal_chat(self):
        proxy = load_proxy_module()
        # Confirmed attack/probe mutations MUST match
        for method, path in [
            ("POST", "/api/v1/tools/create"),
            ("POST", "/api/v1/tools/id/venv_probe_255719/update"),
            ("DELETE", "/api/v1/tools/id/foo"),
            ("POST", "/api/v1/workspace/tools/create"),
            ("POST", "/api/v1/functions/create"),
            ("POST", "/api/v1/utils/code/execute"),
            ("POST", "/api/v1/mcp"),
            ("POST", "/api/v1/machines/local"),
            ("POST", "/api/v1/auths/api_key"),
            ("POST", "/api/v1/auths/admin/config/update"),
            ("POST", "/api/v1/users/update/role"),
            ("POST", "/api/v1/configs/import"),
            ("POST", "/api/v1/models/create"),
            ("POST", "/api/v1/retrieval/config/update"),
            ("POST", "/api/v1/knowledge/create"),
            # Evasion attempts: traversal, double encoding, uppercase
            ("POST", "/api/v1/chats/../tools/create"),
            ("POST", "/api/v1/chats/%252e%252e/tools/create"),
            ("POST", "/API/V1/FUNCTIONS/CREATE"),
        ]:
            with self.subTest(method=method, path=path):
                self.assertTrue(proxy.is_tripwire_request(method, path))

        # Passive GETs (polled by normal frontend) and normal chat mutations MUST NOT match
        for method, path in [
            ("GET", "/api/v1/tools/"),
            ("GET", "/api/v1/functions/"),
            ("GET", "/api/v1/configs/banners"),
            ("GET", "/api/v1/mcp"),
            ("POST", "/api/chat/completions"),
            ("POST", "/api/v1/chats/new"),
            ("POST", "/api/v1/files/"),
            ("DELETE", "/api/v1/files/12345"),
            ("POST", "/api/v1/auths/update/timezone"),
            ("POST", "/api/v1/auths/sessions/refresh/browser"),
            ("POST", "/api/v1/auths/signout"),
            ("POST", "/api/v1/auths/update/profile"),
            ("POST", "/api/v1/users/user/settings/update"),
            ("POST", "/api/v1/evaluations/feedback"),
            ("POST", "/api/v1/retrieval/process/url"),
        ]:
            with self.subTest(method=method, path=path):
                self.assertFalse(proxy.is_tripwire_request(method, path))

    def test_extract_token_from_bearer_and_cookie(self):
        proxy = load_proxy_module()
        self.assertEqual(
            proxy.extract_bearer_or_cookie_token([(b"authorization", b"Bearer abc.def.ghi")]),
            "abc.def.ghi",
        )
        self.assertEqual(
            proxy.extract_bearer_or_cookie_token([(b"cookie", b"foo=1; token=xyz.123.456; bar=2")]),
            "xyz.123.456",
        )
        self.assertIsNone(proxy.extract_bearer_or_cookie_token([(b"cookie", b"other=1")]))

    def test_enforce_tripwire_locks_non_admin_and_spares_admin(self):
        import asyncio
        import io
        from contextlib import redirect_stdout

        proxy = load_proxy_module()
        calls: list[tuple[str, str]] = []

        def fake_disable(db_url: str, uid: str):
            calls.append((db_url, uid))
            if uid == "admin-uid":
                return {"outcome": "admin", "email": "admin@publicai.co", "previous_role": "admin"}
            return {
                "outcome": "disabled",
                "email": "attacker@example.com",
                "previous_role": "user",
                "sessions_deleted": 1,
                "api_keys_deleted": 0,
                "oauth_sessions_deleted": 1,
            }

        app = proxy.SecretRedactionProxyApp(
            tripwire_enabled=True,
            jwt_secret="unit-test-secret",
            database_url="postgresql://example/db",
            disable_user_fn=fake_disable,
        )

        async def run_case(token_uid: str | None, method: str, path: str):
            sent = []

            async def fake_send(msg):
                sent.append(msg)

            async def fake_receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            headers = [
                (b"cf-connecting-ip", b"203.0.113.42"),
                (b"user-agent", b"python-requests/2.31.0"),
            ]
            if token_uid is not None:
                headers.append((b"authorization", f"Bearer tok-{token_uid}".encode()))
            scope = {
                "type": "http",
                "method": method,
                "path": path,
                "query_string": b"",
                "headers": headers,
            }
            with mock.patch.object(
                proxy,
                "verify_webui_jwt",
                side_effect=lambda tok, _sec: tok.removeprefix("tok-") if tok.startswith("tok-") else None,
            ):
                proxied = False

                async def fake_proxy(s, r, snd):
                    nonlocal proxied
                    proxied = True

                with mock.patch.object(app, "_proxy_http_stream", side_effect=fake_proxy):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        await app._handle_http(scope, fake_receive, fake_send)
                    return sent, proxied, buf.getvalue()

        # 1. Non-admin probe -> disabled + 403 + ERROR log
        sent, proxied, logs = asyncio.run(run_case("attacker-uid", "POST", "/api/v1/tools/create"))
        self.assertFalse(proxied)
        self.assertEqual(sent[0]["status"], 403)
        self.assertIn("security_tripwire_user_disabled", logs)
        self.assertIn("attacker@example.com", logs)
        self.assertEqual(len(calls), 1)

        # 2. Immediate burst repeat -> blocked from in-memory cache without re-hitting DB
        sent2, proxied2, _ = asyncio.run(run_case("attacker-uid", "POST", "/api/v1/functions/create"))
        self.assertFalse(proxied2)
        self.assertEqual(sent2[0]["status"], 403)
        self.assertEqual(len(calls), 1)

        # 3. Admin -> NOT blocked, forwarded normally to upstream
        sent3, proxied3, logs3 = asyncio.run(run_case("admin-uid", "POST", "/api/v1/functions/create"))
        self.assertTrue(proxied3)
        self.assertEqual(sent3, [])
        self.assertEqual(logs3, "")

        # 4. Unauthenticated probe -> 403 without hitting DB
        db_calls_before = len(calls)
        sent4, proxied4, logs4 = asyncio.run(run_case(None, "POST", "/api/v1/tools/create"))
        self.assertFalse(proxied4)
        self.assertEqual(sent4[0]["status"], 403)
        self.assertIn("security_tripwire_unauthenticated", logs4)
        self.assertEqual(len(calls), db_calls_before)

        # 5. Normal chat request -> forwarded directly without touching tripwire/DB
        sent5, proxied5, logs5 = asyncio.run(run_case("normal-uid", "POST", "/api/chat/completions"))
        self.assertTrue(proxied5)
        self.assertEqual(len(calls), db_calls_before)
        self.assertEqual(logs5, "")


if __name__ == "__main__":
    unittest.main()
