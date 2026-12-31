#!/usr/bin/env python3
import os
import sys
import time
import json
import uuid
import secrets
import urllib.request
import yaml
import psycopg2
from psycopg2.extras import Json

def emit_helper_job_telemetry(span_name, start_ts, ok, attrs=None, err_msg=""):
    end_ts = time.time()
    dur_s = max(end_ts - start_ts, 0.001)
    service_name = os.getenv("OTEL_SERVICE_NAME", "openwebui-config-syncer")
    summary = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end_ts)),
        "level": "INFO" if ok else "ERROR",
        "service": service_name,
        "job": span_name,
        "status": "success" if ok else "failed",
        "duration_ms": round(dur_s * 1000, 2),
        **(attrs or {}),
    }
    if err_msg:
        summary["error"] = str(err_msg)[:300]
    print(json.dumps(summary), flush=True)

    otlp_http = (os.getenv("OTEL_EXPORTER_OTLP_HTTP_ENDPOINT") or "").strip().rstrip("/")
    if not otlp_http:
        return
    otlp_attrs = []
    for k, v in (attrs or {}).items():
        if isinstance(v, bool):
            otlp_attrs.append({"key": k, "value": {"boolValue": v}})
        elif isinstance(v, int):
            otlp_attrs.append({"key": k, "value": {"intValue": str(v)}})
        elif isinstance(v, float):
            otlp_attrs.append({"key": k, "value": {"doubleValue": v}})
        else:
            otlp_attrs.append({"key": k, "value": {"stringValue": str(v)[:256]}})
    try:
        trace_body = json.dumps({
            "resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
                "scopeSpans": [{
                    "scope": {"name": "publicai.helper_job"},
                    "spans": [{
                        "traceId": secrets.token_hex(16),
                        "spanId": secrets.token_hex(8),
                        "name": span_name,
                        "kind": 1,
                        "startTimeUnixNano": str(int(start_ts * 1e9)),
                        "endTimeUnixNano": str(int(end_ts * 1e9)),
                        "attributes": otlp_attrs,
                        "status": {"code": 1 if ok else 2, "message": "" if ok else str(err_msg)[:200]},
                    }],
                }],
            }]
        }).encode("utf-8")
        urllib.request.urlopen(
            urllib.request.Request(f"{otlp_http}/v1/traces", data=trace_body, method="POST", headers={"Content-Type": "application/json"}),
            timeout=4,
        ).close()
    except Exception:
        pass
    try:
        now_ns = str(int(end_ts * 1e9))
        metrics_body = json.dumps({
            "resourceMetrics": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
                "scopeMetrics": [{
                    "scope": {"name": "publicai.helper_job"},
                    "metrics": [
                        {
                            "name": "helper_job_last_run_status",
                            "gauge": {"dataPoints": [{"timeUnixNano": now_ns, "asInt": "1" if ok else "0", "attributes": [{"key": "job", "value": {"stringValue": service_name}}]}]},
                        },
                        {
                            "name": "helper_job_last_duration_seconds",
                            "gauge": {"dataPoints": [{"timeUnixNano": now_ns, "asDouble": dur_s, "attributes": [{"key": "job", "value": {"stringValue": service_name}}]}]},
                        },
                    ],
                }],
            }]
        }).encode("utf-8")
        urllib.request.urlopen(
            urllib.request.Request(f"{otlp_http}/v1/metrics", data=metrics_body, method="POST", headers={"Content-Type": "application/json"}),
            timeout=4,
        ).close()
    except Exception:
        pass

def wait_for_database_and_tables(db_url, timeout=180):
    """
    Waits for PostgreSQL to be ready and for OpenWebUI's Alembic migrations
    to have created the essential tables (config, model).
    This ensures that on fresh/staging installations, the syncer does not fail
    if it starts while OpenWebUI is still initializing.
    """
    print("Waiting for database connection and OpenWebUI tables (config, model) to be ready...")
    start_time = time.time()
    last_err = None
    while time.time() - start_time < timeout:
        try:
            conn = psycopg2.connect(db_url)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT 
                        to_regclass('public.config') IS NOT NULL AND 
                        to_regclass('public.model') IS NOT NULL AND
                        to_regclass('public.access_grant') IS NOT NULL
                """)
                row = cur.fetchone()
                if row and row[0]:
                    print("Database connection and tables are ready.")
                    return conn
            conn.close()
        except Exception as e:
            last_err = e
        time.sleep(3)
    raise TimeoutError(f"Timed out waiting for database and tables to be ready after {timeout}s: {last_err}")

BARE_MINIMUM_DISABLED_CONFIG_KEYS = (
    # Auth / API keys (Cognito OAuth SSO only; API keys served by Zuplo/LiteLLM, not OpenWebUI)
    "auth.enable_api_keys",
    "ui.enable_login_form",
    "ui.enable_signup",
    "ui.enable_password_change_form",
    # Code execution, agents, automations, runtimes
    "code_execution.enable",
    "code_interpreter.enable",
    "automations.enable",
    "automations.webhooks.enable",
    "subagents.enable",
    "tether.enable",
    "tasks.enable",
    "apps.enable",
    "chat.programmatic_tool_calling.enable",
    "chat.tool_search.enable",
    # External integrations, webhooks, and SSRF surfaces
    "ui.enable_user_webhooks",
    "calendar.enable",
    "calendar.caldav.enable",
    "calendar.publishing.enable",
    "calendar.subscriptions.enable",
    "google_drive.enable",
    "onedrive.enable",
    "direct.enable",
    "direct.integrations.enable",
    "ldap.enable",
    "ollama.enable",
    # Collaboration, sharing, and non-essential workspace surfaces
    "channels.enable",
    "channels.encryption.enable",
    "comments.enable",
    "teams.enable",
    "notes.enable",
    "canvas.enable",
    "artifacts.enable",
    "folders.enable",
    "memories.enable",
    "memories.background_review.enable",
    "ui.enable_community_sharing",
    "users.enable_status",
    "notifications.enable",
    # Unused media generation surfaces
    "image_generation.enable",
    "images.edit.enable",
    "video_generation.enable",
)

BARE_MINIMUM_FORCED_PERMISSIONS = {
    "workspace": {
        "models": False,
        "knowledge": False,
        "prompts": False,
        "tools": False,
        "skills": False,
        "models_import": False,
        "models_export": False,
        "models_hidden": False,
        "prompts_import": False,
        "prompts_export": False,
        "tools_import": False,
        "tools_export": False,
        "skills_import": False,
        "skills_export": False,
    },
    "sharing": {
        "models": False,
        "public_models": False,
        "knowledge": False,
        "public_knowledge": False,
        "prompts": False,
        "public_prompts": False,
        "tools": False,
        "public_tools": False,
        "skills": False,
        "public_skills": False,
        "notes": False,
        "public_notes": False,
        "canvas": False,
        "public_canvas": False,
        "artifacts": False,
        "public_artifacts": False,
        "folders": False,
        "automations": False,
        "public_chats": False,
        "open_chats": False,
        "public_calendars": False,
    },
    "access_grants": {
        "allow_users": False,
        "allow_groups": False,
        "allow_teams": False,
    },
    "chat": {
        "controls": False,
        "valves": False,
        "system_prompt": False,
        "params": False,
        "file_upload": True,
        "web_upload": False,
        "delete": True,
        "delete_message": True,
        "continue_response": True,
        "regenerate_response": True,
        "rate_response": True,
        "edit": True,
        "share": False,
        "export": True,
        "import": False,
        "stt": False,
        "tts": False,
        "call": False,
        "multiple_models": False,
        "temporary": True,
        "side_chat": False,
        "temporary_enforced": False,
    },
    "features": {
        "api_keys": False,
        "notes": False,
        "canvas": False,
        "artifacts": False,
        "folders": False,
        "channels": False,
        "teams": False,
        "encrypted_channels": False,
        "web_search": True,
        "image_generation": False,
        "video_generation": False,
        "code_interpreter": False,
        "memories": False,
        "subagents": False,
        "automations": False,
        "calendar": False,
        "webhooks": False,
        "tether": False,
        "direct_tool_servers": False,
    },
    "settings": {
        "interface": True,
    },
}


def _apply_bare_minimum_permissions(perms):
    """Return (updated_perms, changed) enforcing bare-minimum chat-only permissions."""
    if not isinstance(perms, dict):
        perms = {}
    else:
        perms = json.loads(json.dumps(perms))
    changed = False

    for section, expected_fields in BARE_MINIMUM_FORCED_PERMISSIONS.items():
        current_section = perms.get(section)
        if not isinstance(current_section, dict):
            current_section = {}
            perms[section] = current_section
            changed = True
        for field, expected_val in expected_fields.items():
            if current_section.get(field) is not expected_val:
                current_section[field] = expected_val
                changed = True

    return perms, changed


def _enforce_bare_minimum_permissions(cur, now):
    """Declaratively enforce bare-minimum chat-only permissions in config and all groups."""
    if not hasattr(cur, "fetchone"):
        return

    cur.execute("SELECT value FROM config WHERE key = %s", ("user.permissions",))
    row = cur.fetchone()
    existing_perms = row[0] if row else None
    if isinstance(existing_perms, str):
        existing_perms = json.loads(existing_perms)

    updated_perms, changed = _apply_bare_minimum_permissions(existing_perms)
    if changed or row is None:
        cur.execute("""
            INSERT INTO config (key, value, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE
            SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
        """, ("user.permissions", Json(updated_perms), now))
        print("Hardened config['user.permissions']: enforced bare-minimum chat-only permissions.")

    if not hasattr(cur, "fetchall"):
        return

    cur.execute("SELECT to_regclass('public.\"group\"') IS NOT NULL")
    has_group_table = cur.fetchone()
    if not has_group_table or not has_group_table[0]:
        return

    cur.execute('SELECT id, name, permissions FROM "group" WHERE permissions IS NOT NULL')
    group_rows = cur.fetchall()
    updated_groups = 0
    for gid, gname, gperms in group_rows:
        if isinstance(gperms, str):
            gperms = json.loads(gperms)
        if not isinstance(gperms, dict):
            continue
        new_gperms, gchanged = _apply_bare_minimum_permissions(gperms)
        if gchanged:
            cur.execute(
                'UPDATE "group" SET permissions = %s, updated_at = %s WHERE id = %s',
                (Json(new_gperms), now, gid),
            )
            updated_groups += 1
            print(f"Hardened group '{gname}' ({gid}): enforced bare-minimum chat-only permissions.")
    if updated_groups:
        print(f"Hardened {updated_groups} group permission record(s) to bare-minimum lockdown.")


def _strip_workspace_tool_permissions(perms):
    """Return (updated_perms, changed) with arbitrary-Python tool creation/sharing disabled."""
    if not isinstance(perms, dict):
        perms = {}
    else:
        perms = json.loads(json.dumps(perms))
    changed = False

    workspace = perms.get("workspace")
    if not isinstance(workspace, dict):
        workspace = {}
        perms["workspace"] = workspace
        changed = True
    for field in ("tools", "tools_import"):
        if workspace.get(field) is not False:
            workspace[field] = False
            changed = True

    sharing = perms.get("sharing")
    if not isinstance(sharing, dict):
        sharing = {}
        perms["sharing"] = sharing
        changed = True
    for field in ("tools", "public_tools"):
        if sharing.get(field) is not False:
            sharing[field] = False
            changed = True

    return perms, changed


def _enforce_workspace_tools_disabled(cur, now):
    """Declaratively revoke non-admin workspace.tools permissions from persisted DB config and groups."""
    if not hasattr(cur, "fetchone"):
        return

    cur.execute("SELECT value FROM config WHERE key = %s", ("user.permissions",))
    row = cur.fetchone()
    existing_perms = row[0] if row else None
    if isinstance(existing_perms, str):
        existing_perms = json.loads(existing_perms)

    updated_perms, changed = _strip_workspace_tool_permissions(existing_perms)
    if changed or row is None:
        cur.execute("""
            INSERT INTO config (key, value, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE
            SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
        """, ("user.permissions", Json(updated_perms), now))
        print("Hardened config['user.permissions']: disabled workspace.tools, workspace.tools_import, sharing.tools, and sharing.public_tools.")

    if not hasattr(cur, "fetchall"):
        return

    cur.execute("SELECT to_regclass('public.\"group\"') IS NOT NULL")
    has_group_table = cur.fetchone()
    if not has_group_table or not has_group_table[0]:
        return

    cur.execute('SELECT id, name, permissions FROM "group" WHERE permissions IS NOT NULL')
    group_rows = cur.fetchall()
    updated_groups = 0
    for gid, gname, gperms in group_rows:
        if isinstance(gperms, str):
            gperms = json.loads(gperms)
        if not isinstance(gperms, dict):
            continue
        new_gperms, gchanged = _strip_workspace_tool_permissions(gperms)
        if gchanged:
            cur.execute(
                'UPDATE "group" SET permissions = %s, updated_at = %s WHERE id = %s',
                (Json(new_gperms), now, gid),
            )
            updated_groups += 1
            print(f"Hardened group '{gname}' ({gid}): disabled workspace.tools/tools_import/sharing.tools.")
    if updated_groups:
        print(f"Hardened {updated_groups} group permission record(s) in database.")


SECRET_REDACTION_TRIGGER_SPECS = (
    # (table_name, trigger_name, function_name, column_assignments_sql)
    (
        "chat_message",
        "trg_publicai_redact_chat_message",
        "publicai_trg_redact_chat_message",
        """
            NEW.content := publicai_redact_secrets_json(NEW.content);
            NEW.output := publicai_redact_secrets_json(NEW.output);
            NEW.files := publicai_redact_secrets_json(NEW.files);
            NEW.sources := publicai_redact_secrets_json(NEW.sources);
            NEW.data := publicai_redact_secrets_json(NEW.data);
            NEW.context_summary := publicai_redact_secrets_text(NEW.context_summary);
        """,
    ),
    (
        "chat",
        "trg_publicai_redact_chat",
        "publicai_trg_redact_chat",
        """
            NEW.title := publicai_redact_secrets_text(NEW.title);
            NEW.chat := publicai_redact_secrets_json(NEW.chat);
            NEW.summary := publicai_redact_secrets_text(NEW.summary);
        """,
    ),
    (
        "shared_chat",
        "trg_publicai_redact_shared_chat",
        "publicai_trg_redact_shared_chat",
        """
            NEW.title := publicai_redact_secrets_text(NEW.title);
            NEW.chat := publicai_redact_secrets_json(NEW.chat);
        """,
    ),
    (
        "file",
        "trg_publicai_redact_file",
        "publicai_trg_redact_file",
        """
            NEW.data := publicai_redact_secrets_json(NEW.data);
        """,
    ),
    (
        "document_chunk",
        "trg_publicai_redact_document_chunk",
        "publicai_trg_redact_document_chunk",
        """
            NEW.text := publicai_redact_secrets_text(NEW.text);
            NEW.vmetadata := publicai_redact_secrets_jsonb(NEW.vmetadata);
        """,
    ),
    (
        "note",
        "trg_publicai_redact_note",
        "publicai_trg_redact_note",
        """
            NEW.title := publicai_redact_secrets_text(NEW.title);
            NEW.data := publicai_redact_secrets_json(NEW.data);
        """,
    ),
    (
        "note_history",
        "trg_publicai_redact_note_history",
        "publicai_trg_redact_note_history",
        """
            NEW.title := publicai_redact_secrets_text(NEW.title);
            NEW.snapshot := publicai_redact_secrets_json(NEW.snapshot);
        """,
    ),
    (
        "user",
        "trg_publicai_redact_user",
        "publicai_trg_redact_user",
        """
            NEW.settings := publicai_redact_secrets_json(NEW.settings);
            NEW.info := publicai_redact_secrets_json(NEW.info);
        """,
    ),
)

SECRET_REDACTION_HELPER_FUNCTIONS_SQL = r"""
CREATE OR REPLACE FUNCTION publicai_has_secret_marker(val text)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
AS $fn$
    SELECT val IS NOT NULL
       AND length(val) >= 20
       AND (
           val ~ '(sk-|[sr]k_live_|AIzaSy|AKIA|ASIA|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|xox[baprs]-|gsk_|hf_|pplx-|r8_|xai-|PMAK-|POSTMAN_|SG\.|[A-Za-z0-9]{3}8Q~[A-Za-z0-9._~-]{30}|BEGIN [A-Z0-9 ]*PRIVATE KEY|[0-9]{8,10}:[A-Za-z0-9_-]{35})'
           OR val ~* '(API_KEY|API_SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|BOT_TOKEN|CLIENT_SECRET|PRIVATE_KEY|JWT_SECRET|ENCRYPTION_KEY)[[:space:]]*["'']?[[:space:]]*[:=]'
       );
$fn$;

CREATE OR REPLACE FUNCTION publicai_redact_secrets_text(val text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
DECLARE
    res text := val;
BEGIN
    IF NOT publicai_has_secret_marker(res) THEN
        RETURN res;
    END IF;

    -- 1. PEM private key blocks (in PostgreSQL ARE, '.' matches newlines by default)
    IF res ~ '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' THEN
        res := regexp_replace(
            res,
            '(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----).*?(-----END [A-Z0-9 ]*PRIVATE KEY-----)',
            E'\\1\n********REDACTED_PRIVATE_KEY********\n\\2',
            'g'
        );
    END IF;

    -- 2. Anthropic Claude API keys (sk-ant-api...)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(sk-ant-a)[A-Za-z0-9_-]{24,}([A-Za-z0-9_-]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 3. OpenAI project / service-account / admin keys (sk-proj-, sk-svcacct-, sk-admin-)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(sk-(?:proj|svca|admi)-?)[A-Za-z0-9_-]{20,}([A-Za-z0-9_-]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 4. Standard OpenAI / DeepSeek sk-... keys (32+ chars total, excluding already-masked)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(sk-[A-Za-z0-9]{5})[A-Za-z0-9_-]{20,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 5. Google / Gemini / Firebase API keys (AIzaSy..., 39 chars)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(AIzaSy[A-Za-z0-9_-]{2})[A-Za-z0-9_-]{27}([A-Za-z0-9_-]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 6. AWS Access Key IDs (AKIA / ASIA, 20 chars)
    res := regexp_replace(
        res,
        '(^|[^A-Z0-9])((?:AKIA|ASIA)[A-Z0-9]{2})[A-Z0-9]{10}([A-Z0-9]{4})([^A-Z0-9]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 7. Microsoft Azure Client Secrets (40 chars with 8Q~ marker, e.g. EuR8Q~...)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9._~-])([A-Za-z0-9]{3}8Q~)[A-Za-z0-9._~-]{30}([A-Za-z0-9._~-]{4})([^A-Za-z0-9._~-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 8. GitHub fine-grained & classic tokens
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(github_p)[A-Za-z0-9_]{30,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(gh[pousr]_[A-Za-z0-9]{2})[A-Za-z0-9]{26,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 9. GitLab personal access tokens
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(glpat-[A-Za-z0-9_-]{2})[A-Za-z0-9_-]{14,}([A-Za-z0-9_-]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 10. Stripe live/restricted keys
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])([sr]k_live_)[A-Za-z0-9]{16,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 11. Slack tokens (xoxb-, xoxp-, xoxa-, xoxr-, xoxs-)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(xox[baprs]-[A-Za-z0-9]{2})[A-Za-z0-9-]{20,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 12. Groq (gsk_), Hugging Face (hf_), Perplexity (pplx-), Replicate (r8_), xAI (xai-)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(gsk_[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(hf_[A-Za-z0-9]{3})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(pplx-[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(r8_[A-Za-z0-9]{3})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(xai-[A-Za-z0-9]{2})[A-Za-z0-9]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 13. Postman API keys (PMAK-... and POSTMAN_...)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(PMAK-[A-Za-z0-9]{3})[A-Za-z0-9-]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_-])(POSTMAN_)[A-Za-z0-9._-]{24,}([A-Za-z0-9]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 14. SendGrid API keys (SG.<22>.<43>)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_.-])(SG\.[A-Za-z0-9_-]{3})[A-Za-z0-9_.-]{40,}([A-Za-z0-9_-]{4})([^A-Za-z0-9_.-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 15. Telegram Bot Tokens (<8-10 digits>:<35 chars>)
    res := regexp_replace(
        res,
        '(^|[^A-Za-z0-9_:-])([0-9]{6})[0-9]{2,4}:[A-Za-z0-9_-]{31}([A-Za-z0-9_-]{4})([^A-Za-z0-9_-]|$)',
        '\1\2********\3\4',
        'g'
    );

    -- 16. Contextual .env / JSON / YAML secret assignments (e.g. BINANCE_API_KEY=..., *_API_SECRET=..., JWT_SECRET=...)
    -- Only matches single-token values >= 28 chars without spaces, stars, or common placeholders.
    -- Note: avoid non-greedy quantifiers so PostgreSQL ARE keeps the token body quantifier greedy.
    res := regexp_replace(
        res,
        '((?:[A-Z0-9_]*(?:API_KEY|API_SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|BOT_TOKEN|CLIENT_SECRET|PRIVATE_KEY|JWT_SECRET|ENCRYPTION_KEY))[[:space:]]*["'']?[[:space:]]*[:=][[:space:]]*["'']?)(?!your[_-]|dummy|example|placeholder|changeme|replace[_-]|test[_-]|fake[_-]|xxx)([A-Za-z0-9/+._~-]{6})[A-Za-z0-9/+._~-]{18,}([A-Za-z0-9/+._~-]{4})([^A-Za-z0-9/+._~-]|$)',
        '\1\2********\3\4',
        'gi'
    );

    RETURN res;
END;
$fn$;

CREATE OR REPLACE FUNCTION publicai_redact_secrets_jsonb(val jsonb)
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
DECLARE
    t text;
    txt text;
    res jsonb;
    k text;
    v jsonb;
BEGIN
    IF val IS NULL THEN
        RETURN NULL;
    END IF;

    t := jsonb_typeof(val);
    IF t = 'string' THEN
        txt := val #>> '{}';
        RETURN to_jsonb(publicai_redact_secrets_text(txt));
    ELSIF t = 'array' THEN
        IF NOT publicai_has_secret_marker(val::text) THEN
            RETURN val;
        END IF;
        SELECT coalesce(jsonb_agg(publicai_redact_secrets_jsonb(elem)), '[]'::jsonb)
        INTO res
        FROM jsonb_array_elements(val) AS elem;
        RETURN res;
    ELSIF t = 'object' THEN
        IF NOT publicai_has_secret_marker(val::text) THEN
            RETURN val;
        END IF;
        res := '{}'::jsonb;
        FOR k, v IN SELECT * FROM jsonb_each(val) LOOP
            res := res || jsonb_build_object(k, publicai_redact_secrets_jsonb(v));
        END LOOP;
        RETURN res;
    ELSE
        RETURN val;
    END IF;
END;
$fn$;

CREATE OR REPLACE FUNCTION publicai_redact_secrets_json(val json)
RETURNS json
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
BEGIN
    IF val IS NULL THEN
        RETURN NULL;
    END IF;

    IF NOT publicai_has_secret_marker(val::text) THEN
        RETURN val;
    END IF;

    BEGIN
        RETURN publicai_redact_secrets_jsonb(val::jsonb)::json;
    EXCEPTION WHEN OTHERS THEN
        -- Fallback if a json column contains characters jsonb rejects (e.g. \u0000)
        RETURN val;
    END;
END;
$fn$;
"""


def _sync_secret_redaction_triggers(cur, enabled: bool) -> int:
    """Install or remove PostgreSQL BEFORE INSERT OR UPDATE secret-redaction triggers.

    Keeps API keys from ever being persisted in plaintext across chat messages,
    chat titles/JSON, shared chats, extracted file data, pgvector chunks, notes,
    and user settings while letting /api/chat/completions pass raw prompts to LLMs.
    """
    if not hasattr(cur, "fetchone"):
        return 0

    if enabled:
        cur.execute(SECRET_REDACTION_HELPER_FUNCTIONS_SQL)

    touched = 0
    for table_name, trigger_name, fn_name, assignments_sql in SECRET_REDACTION_TRIGGER_SPECS:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f'public."{table_name}"',))
        exists_row = cur.fetchone()
        if not exists_row or not exists_row[0]:
            continue

        cur.execute(f'DROP TRIGGER IF EXISTS {trigger_name} ON public."{table_name}"')
        if enabled:
            cur.execute(
                f"""
                CREATE OR REPLACE FUNCTION {fn_name}()
                RETURNS trigger
                LANGUAGE plpgsql
                AS $trg$
                BEGIN
                    {assignments_sql}
                    RETURN NEW;
                END;
                $trg$;
                """
            )
            cur.execute(
                f"""
                CREATE TRIGGER {trigger_name}
                BEFORE INSERT OR UPDATE ON public."{table_name}"
                FOR EACH ROW
                EXECUTE FUNCTION {fn_name}();
                """
            )
            touched += 1
        else:
            cur.execute(f"DROP FUNCTION IF EXISTS {fn_name}()")
            touched += 1

    if not enabled:
        cur.execute("DROP FUNCTION IF EXISTS publicai_redact_secrets_json(json)")
        cur.execute("DROP FUNCTION IF EXISTS publicai_redact_secrets_jsonb(jsonb)")
        cur.execute("DROP FUNCTION IF EXISTS publicai_redact_secrets_text(text)")
        print(f"Disabled PostgreSQL secret-redaction triggers across {touched} table(s).")
    else:
        print(f"Installed PostgreSQL secret-redaction triggers across {touched} table(s).")
    return touched


def sync_config():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL is not set, skipping config sync.")
        return

    litellm_endpoint = os.environ.get("LITELLM_ENDPOINT", "http://litellm-service.platform.svc.cluster.local:4000/v1")
    litellm_api_key = os.environ.get("LITELLM_API_KEY")
    default_model = os.environ.get("DEFAULT_MODEL", "swiss-ai/apertus-v1.5-70b")
    tika_server_version = str(os.environ.get("TIKA_SERVER_VERSION", "4"))
    reranker_url = os.environ.get("RAG_EXTERNAL_RERANKER_URL") or f"{litellm_endpoint.rstrip('/')}/rerank"
    config_file = os.environ.get("MODELS_CONFIG_FILE", "/config/models.yaml")
    enforce_workspace_tools_disabled = os.environ.get("ENFORCE_WORKSPACE_TOOLS_DISABLED", "true").lower() == "true"
    enforce_bare_minimum_lockdown = os.environ.get("ENFORCE_BARE_MINIMUM_LOCKDOWN", "true").lower() == "true"
    enable_tool_sandbox = os.environ.get("ENABLE_TOOL_SANDBOX", "true").lower() == "true"
    tool_sandbox_engine = os.environ.get("TOOL_SANDBOX_ENGINE", "monty").strip() or "monty"
    enable_secret_redaction_triggers = os.environ.get("ENABLE_SECRET_REDACTION_TRIGGERS", "").lower()

    conn = wait_for_database_and_tables(db_url)
    cur = conn.cursor()

    now = int(time.time())

    # OpenWebUI v0.14+ renamed task.model.* config keys to system_model.* at startup.
    # Detect which key namespace is active so v0.14+ does not accumulate stale task.model.* rows
    # while v0.12.x continues syncing task.model.*.
    uses_system_model_keys = False
    try:
        cur.execute("SELECT 1 FROM config WHERE key LIKE 'system_model.%' LIMIT 1")
        uses_system_model_keys = cur.fetchone() is not None
    except Exception:
        uses_system_model_keys = False

    # 1. Synchronize connection settings and RAG defaults in config table
    print(f"Syncing connection settings to LiteLLM endpoint: {litellm_endpoint}")
    config_updates = {
        "openai.api_base_urls": [litellm_endpoint],
        "openai.api_configs": {
            "0": {
                "enable": True,
                "tags": [],
                "prefix_id": "",
                "model_ids": [],
                "connection_type": "local",
                "auth_type": "bearer"
            }
        },
        "rag.openai.api_base_url": litellm_endpoint,
        "rag.external_reranker_url": reranker_url,
        "rag.embedding_engine": "openai",
        "rag.embedding_model": "Cohere/Cohere-embed-multilingual-v3.0",
        "rag.reranking_engine": "external",
        "rag.reranking_model": "Cohere/rerank-v3.5",
        "rag.tika_server_version": tika_server_version,
        "ui.default_models": default_model,
        "ui.default_pinned_models": default_model,
        "tools.sandbox.enable": enable_tool_sandbox,
        "tools.sandbox.engine": tool_sandbox_engine,
    }
    if uses_system_model_keys:
        config_updates["system_model.default"] = default_model
        config_updates["system_model.external"] = default_model
    else:
        config_updates["task.model.default"] = default_model
        config_updates["task.model.external"] = default_model

    if litellm_api_key:
        print("Configuring LiteLLM API key for OpenAI and RAG connections.")
        config_updates["openai.api_keys"] = [litellm_api_key]
        config_updates["rag.openai.api_key"] = litellm_api_key
        config_updates["rag.external_reranker_api_key"] = litellm_api_key

    if enforce_bare_minimum_lockdown:
        print(f"Enforcing bare-minimum lockdown across {len(BARE_MINIMUM_DISABLED_CONFIG_KEYS)} persisted feature flags.")
        for cfg_key in BARE_MINIMUM_DISABLED_CONFIG_KEYS:
            config_updates[cfg_key] = False

    for key, val in config_updates.items():
        cur.execute("""
            INSERT INTO config (key, value, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE
            SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
        """, (key, Json(val), now))

    if enforce_bare_minimum_lockdown:
        _enforce_bare_minimum_permissions(cur, now)
    elif enforce_workspace_tools_disabled:
        _enforce_workspace_tools_disabled(cur, now)

    if enable_secret_redaction_triggers in ("true", "false"):
        _sync_secret_redaction_triggers(cur, enabled=(enable_secret_redaction_triggers == "true"))

    # 2. Synchronize models table with declarative model definitions
    if os.path.exists(config_file):
        with open(config_file, "r") as f:
            doc = yaml.safe_load(f)
        models = doc.get("models", [])
        print(f"Loaded {len(models)} declared chat models from {config_file}")

        # Fetch active admin user for ownership attribution (or fallback to 'system' on blank DB)
        admin_user_id = "system"
        try:
            cur.execute("SELECT id FROM \"user\" WHERE role = 'admin' ORDER BY created_at ASC LIMIT 1")
            admin_row = cur.fetchone()
            if admin_row:
                admin_user_id = admin_row[0]
                # Reassign any models previously set to 'system' to this newly registered admin
                cur.execute("UPDATE model SET user_id = %s WHERE user_id = 'system'", (admin_user_id,))
        except Exception as e:
            print(f"Notice: Could not query admin user (falling back to 'system'): {e}")

        active_model_ids = []
        for m in models:
            mid = m["id"]
            name = m["name"]
            base_id = m.get("base_model_id")
            visibility = "private" if m.get("private") is True else str(m.get("visibility", "public")).lower()
            if visibility not in ("public", "private"):
                raise ValueError(f"Invalid visibility '{visibility}' for model '{mid}'. Expected 'public' or 'private'.")
            meta = m.get("meta", {})
            params = m.get("params", {})
            active_model_ids.append(mid)

            cur.execute("""
                INSERT INTO model (id, user_id, base_model_id, name, meta, params, is_active, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, true, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    base_model_id = EXCLUDED.base_model_id,
                    meta = EXCLUDED.meta,
                    params = EXCLUDED.params,
                    is_active = true,
                    updated_at = EXCLUDED.updated_at
            """, (mid, admin_user_id, base_id, name, json.dumps(meta), json.dumps(params), now, now))

            if visibility == "private":
                cur.execute("""
                    DELETE FROM access_grant
                    WHERE resource_type = 'model'
                      AND resource_id = %s
                      AND principal_type = 'user'
                      AND principal_id = '*'
                """, (mid,))
            else:
                cur.execute("""
                    INSERT INTO access_grant (id, resource_type, resource_id, principal_type, principal_id, permission, created_at)
                    VALUES (%s, 'model', %s, 'user', '*', 'read', %s)
                    ON CONFLICT (resource_type, resource_id, principal_type, principal_id, permission) DO NOTHING
                """, (str(uuid.uuid4()), mid, now))

            print(f"  ✓ Upserted model: {mid} ({name}) [visibility={visibility}]")

        # Ensure private RAG models (chat-private) are in DB as is_active = false so they never appear in user dropdowns
        private_rag_models = [
            ("Cohere/Cohere-embed-multilingual-v3.0", "Cohere Multilingual Embeddings"),
            ("Cohere/rerank-v3.5", "Cohere Reranker")
        ]
        for p_id, p_name in private_rag_models:
            cur.execute("""
                INSERT INTO model (id, user_id, base_model_id, name, meta, params, is_active, created_at, updated_at)
                VALUES (%s, %s, NULL, %s, %s, '{}', false, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    is_active = false,
                    meta = EXCLUDED.meta,
                    updated_at = EXCLUDED.updated_at
            """, (p_id, admin_user_id, p_name, json.dumps({"hidden": True, "capabilities": None}), now, now))
            cur.execute("""
                DELETE FROM access_grant
                WHERE resource_type = 'model'
                  AND resource_id = %s
                  AND principal_type = 'user'
                  AND principal_id = '*'
            """, (p_id,))

        # Deactivate any legacy/undeclared models so users only see the declared chat models
        if active_model_ids:
            cur.execute("""
                UPDATE model
                SET is_active = false, updated_at = %s
                WHERE id NOT IN %s AND is_active = true
            """, (now, tuple(active_model_ids)))
            deactivated_count = cur.rowcount
            if deactivated_count > 0:
                print(f"Deactivated {deactivated_count} undeclared/legacy models in database.")

    conn.commit()
    cur.close()
    conn.close()
    print("Database sync completed successfully.")

    # 3. Invalidate Redis model caches so changes take effect immediately
    redis_url = os.environ.get("REDIS_URL")
    if redis_url:
        try:
            import redis
            print("Connecting to Redis to clear cached model listings...")
            r = redis.Redis.from_url(redis_url)
            redis_key_prefix = os.environ.get("REDIS_KEY_PREFIX", "{open-webui}").rstrip(":")
            pattern = f"{redis_key_prefix}:*models*" if redis_key_prefix else "*models*"
            keys = list(r.scan_iter(match=pattern))
            if keys:
                deleted = 0
                for key in keys:
                    deleted += r.delete(key)
                print(f"Cleared {deleted} model cache keys in Redis (pattern={pattern}).")
            else:
                print(f"No model cache keys found in Redis (pattern={pattern}).")
        except Exception as e:
            print(f"Notice: Redis cache invalidation error (non-fatal): {e}")

if __name__ == "__main__":
    start_ts = time.time()
    try:
        sync_config()
        emit_helper_job_telemetry("openwebui.config_sync", start_ts, True)
    except Exception as exc:
        emit_helper_job_telemetry("openwebui.config_sync", start_ts, False, err_msg=str(exc))
        raise
