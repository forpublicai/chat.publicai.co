#!/usr/bin/env python3
"""
Hourly user synchronization from AWS Cognito and Auth0 into Listmonk.

Scaled for large user pools (60k+ users):
- Uses boto3 adaptive retry mode for Cognito ListUsers pagination.
- Uses Auth0 Bulk User Export Job (no 1,000-user search cap).
- Uses a bounded ThreadPoolExecutor with retry/backoff for Listmonk API upserts.
- Filters for verified users only (when VERIFIED_ONLY=true, the default).
- Deduplicates users by lowercased email across Cognito and Auth0.
- Preserves existing subscriber opt-outs (never re-enables blocklisted users
  and never re-subscribes a user to a list they unsubscribed from).
"""

import concurrent.futures
import gzip
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

import boto3
from botocore.config import Config as BotoConfig

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("listmonk-user-sync")

PLACEHOLDER = "placeholder-replace-in-console"


def env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def http_json(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
    retries: int = 3,
) -> Dict[str, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(2 ** attempt, 10))
                continue
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < retries:
                time.sleep(min(2 ** attempt, 10))
                continue
            raise RuntimeError(f"Network error {method} {url}: {exc}") from exc
    return {}


def fetch_cognito_users(pool_id: str, region: str, verified_only: bool) -> Dict[str, Dict[str, Any]]:
    """Fetch confirmed (and optionally email-verified) users from AWS Cognito."""
    if not pool_id or pool_id == PLACEHOLDER:
        log.warning("COGNITO_USER_POOL_ID not configured; skipping Cognito sync.")
        return {}

    client = boto3.client(
        "cognito-idp",
        region_name=region,
        config=BotoConfig(
            retries={"max_attempts": 10, "mode": "adaptive"},
            read_timeout=30,
            connect_timeout=10,
        ),
    )
    paginator = client.get_paginator("list_users")
    users: Dict[str, Dict[str, Any]] = {}
    scanned = 0

    for page in paginator.paginate(UserPoolId=pool_id, PaginationConfig={"PageSize": 60}):
        for u in page.get("Users", []):
            scanned += 1
            if not u.get("Enabled", True):
                continue
            if verified_only and u.get("UserStatus") != "CONFIRMED":
                continue

            attrs = {a["Name"]: a["Value"] for a in u.get("Attributes", [])}
            email = (attrs.get("email") or "").strip().lower()
            if not email:
                continue
            if verified_only and attrs.get("email_verified", "").lower() != "true":
                continue

            name = (
                attrs.get("name")
                or f"{attrs.get('given_name', '')} {attrs.get('family_name', '')}".strip()
                or email.split("@")[0]
            )
            users[email] = {
                "email": email,
                "name": name,
                "cognito_sub": attrs.get("sub") or u.get("Username", ""),
            }

        if scanned and scanned % 6000 == 0:
            log.info("Cognito: progress — scanned %d accounts (%d eligible)...", scanned, len(users))

    log.info("Cognito: scanned %d accounts, matched %d eligible users.", scanned, len(users))
    return users


def fetch_auth0_users(
    domain: str,
    client_id: str,
    client_secret: str,
    verified_only: bool,
) -> Dict[str, Dict[str, Any]]:
    """Fetch verified, non-blocked users from Auth0 via Bulk User Export Job."""
    if not domain or not client_id or not client_secret or PLACEHOLDER in (client_id, client_secret):
        log.warning("Auth0 M2M credentials not configured; skipping Auth0 sync.")
        return {}

    base = f"https://{domain.removeprefix('https://').removeprefix('http://').rstrip('/')}"
    token_resp = http_json(
        "POST",
        f"{base}/oauth/token",
        payload={
            "client_id": client_id,
            "client_secret": client_secret,
            "audience": f"{base}/api/v2/",
            "grant_type": "client_credentials",
        },
    )
    access_token = token_resp["access_token"]
    auth_headers = {"Authorization": f"Bearer {access_token}"}

    # Start bulk export job (avoids Auth0's 1,000-user search pagination cap)
    job = http_json(
        "POST",
        f"{base}/api/v2/jobs/users-exports",
        headers=auth_headers,
        payload={
            "format": "json",
            "fields": [
                {"name": "email"},
                {"name": "email_verified"},
                {"name": "name"},
                {"name": "user_id"},
                {"name": "blocked"},
            ],
        },
    )
    job_id = job["id"]
    log.info("Auth0: started bulk user export job %s", job_id)

    location = None
    for _ in range(120):
        status_resp = http_json("GET", f"{base}/api/v2/jobs/{job_id}", headers=auth_headers)
        status = status_resp.get("status")
        if status == "completed":
            location = status_resp.get("location")
            break
        if status == "failed":
            raise RuntimeError(f"Auth0 export job {job_id} failed: {status_resp}")
        time.sleep(5)

    if not location:
        raise RuntimeError(f"Auth0 export job {job_id} timed out waiting for completion.")

    with urllib.request.urlopen(location, timeout=120) as resp:
        raw_bytes = resp.read()
    try:
        text = gzip.decompress(raw_bytes).decode("utf-8")
    except OSError:
        text = raw_bytes.decode("utf-8")

    users: Dict[str, Dict[str, Any]] = {}
    scanned = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        scanned += 1
        record = json.loads(line)
        if record.get("blocked"):
            continue
        email = (record.get("email") or "").strip().lower()
        if not email:
            continue
        if verified_only and not record.get("email_verified", False):
            continue
        name = (record.get("name") or "").strip() or email.split("@")[0]
        users[email] = {
            "email": email,
            "name": name,
            "auth0_id": record.get("user_id", ""),
        }

    log.info("Auth0: scanned %d accounts, matched %d eligible users.", scanned, len(users))
    return users


class ListmonkClient:
    def __init__(self, base_url: str, api_user: str, api_token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"token {api_user}:{api_token}"}

    def ensure_list(self, name: str, description: str) -> int:
        resp = http_json("GET", f"{self.base_url}/api/lists?per_page=all", headers=self.headers)
        for lst in resp.get("data", {}).get("results", []):
            if lst.get("name") == name:
                return int(lst["id"])

        created = http_json(
            "POST",
            f"{self.base_url}/api/lists",
            headers=self.headers,
            payload={
                "name": name,
                "type": "private",
                "optin": "single",
                "description": description,
            },
        )
        list_id = int(created["data"]["id"])
        log.info("Listmonk: created list '%s' (id=%d)", name, list_id)
        return list_id

    def fetch_all_subscribers(self) -> Dict[str, Dict[str, Any]]:
        """Return compact existing subscriber state keyed by lowercased email."""
        subscribers: Dict[str, Dict[str, Any]] = {}
        page = 1
        per_page = 1000
        while True:
            resp = http_json(
                "GET",
                f"{self.base_url}/api/subscribers?page={page}&per_page={per_page}",
                headers=self.headers,
                timeout=60,
            )
            results = resp.get("data", {}).get("results", [])
            if not results:
                break
            for sub in results:
                email = (sub.get("email") or "").strip().lower()
                if email:
                    # Keep only the fields we need to minimize RAM usage at 60k+ users
                    subscribers[email] = {
                        "id": int(sub["id"]),
                        "name": sub.get("name") or "",
                        "status": sub.get("status", "enabled"),
                        "attribs": sub.get("attribs") or {},
                        "lists": [
                            (int(lst["id"]), lst.get("subscription_status", ""))
                            for lst in sub.get("lists", [])
                        ],
                    }
            if len(results) < per_page:
                break
            page += 1
        log.info("Listmonk: loaded %d existing subscribers.", len(subscribers))
        return subscribers

    def create_subscriber(
        self,
        email: str,
        name: str,
        list_ids: List[int],
        attribs: Dict[str, Any],
    ) -> None:
        http_json(
            "POST",
            f"{self.base_url}/api/subscribers",
            headers=self.headers,
            payload={
                "email": email,
                "name": name,
                "status": "enabled",
                "lists": list_ids,
                "attribs": attribs,
                "preconfirm_subscriptions": True,
            },
        )

    def update_subscriber(
        self,
        sub_id: int,
        email: str,
        name: str,
        status: str,
        list_ids: List[int],
        attribs: Dict[str, Any],
    ) -> None:
        http_json(
            "PUT",
            f"{self.base_url}/api/subscribers/{sub_id}",
            headers=self.headers,
            payload={
                "email": email,
                "name": name,
                "status": status,
                "lists": list_ids,
                "attribs": attribs,
                "preconfirm_subscriptions": True,
            },
        )


def main() -> int:
    listmonk_url = os.environ.get(
        "LISTMONK_URL", "http://listmonk-service.listmonk.svc.cluster.local:9000"
    )
    api_user = os.environ.get("LISTMONK_API_USER", "")
    api_token = os.environ.get("LISTMONK_API_TOKEN", "")
    if not api_user or not api_token or api_token == PLACEHOLDER:
        log.error(
            "LISTMONK_API_USER / LISTMONK_API_TOKEN not configured yet. "
            "Create an API user in Listmonk UI and update AWS Secrets Manager."
        )
        return 1

    verified_only = env_bool("VERIFIED_ONLY", True)
    dry_run = env_bool("DRY_RUN", False)
    concurrency = max(1, int(os.environ.get("SYNC_CONCURRENCY", "10")))
    cognito_list_name = os.environ.get("COGNITO_LIST_NAME", "Chat Users (Cognito)")
    auth0_list_name = os.environ.get("AUTH0_LIST_NAME", "API Developers (Auth0)")

    log.info(
        "Starting Listmonk user sync (verified_only=%s, dry_run=%s, concurrency=%d)",
        verified_only,
        dry_run,
        concurrency,
    )

    cognito_users = fetch_cognito_users(
        pool_id=os.environ.get("COGNITO_USER_POOL_ID", ""),
        region=os.environ.get("COGNITO_REGION", os.environ.get("AWS_REGION", "us-east-1")),
        verified_only=verified_only,
    )
    auth0_users = fetch_auth0_users(
        domain=os.environ.get("AUTH0_DOMAIN", ""),
        client_id=os.environ.get("AUTH0_CLIENT_ID", ""),
        client_secret=os.environ.get("AUTH0_CLIENT_SECRET", ""),
        verified_only=verified_only,
    )

    all_emails: Set[str] = set(cognito_users.keys()) | set(auth0_users.keys())
    if not all_emails:
        log.warning("No users fetched from either Cognito or Auth0; nothing to sync.")
        return 0

    lm = ListmonkClient(listmonk_url, api_user, api_token)
    cognito_list_id = lm.ensure_list(
        cognito_list_name, "Auto-synced verified users from AWS Cognito (Chat)"
    )
    auth0_list_id = lm.ensure_list(
        auth0_list_name, "Auto-synced verified users from Auth0 (API / Developer Platform)"
    )
    existing = lm.fetch_all_subscribers()

    creates: List[Tuple[str, str, List[int], Dict[str, Any]]] = []
    updates: List[Tuple[int, str, str, str, List[int], Dict[str, Any]]] = []
    skipped_blocklisted = 0
    unchanged_count = 0

    for email in sorted(all_emails):
        c_user = cognito_users.get(email)
        a_user = auth0_users.get(email)

        desired_lists: Set[int] = set()
        sources: List[str] = []
        attribs_update: Dict[str, Any] = {}

        if c_user:
            desired_lists.add(cognito_list_id)
            sources.append("cognito")
            attribs_update["cognito_sub"] = c_user["cognito_sub"]
        if a_user:
            desired_lists.add(auth0_list_id)
            sources.append("auth0")
            attribs_update["auth0_id"] = a_user["auth0_id"]
        attribs_update["sources"] = sources

        name = (c_user or a_user)["name"]

        if email not in existing:
            creates.append((email, name, sorted(desired_lists), attribs_update))
            continue

        sub = existing[email]
        # Never touch blocklisted subscribers (respect opt-outs/bounces)
        if sub["status"] == "blocklisted":
            skipped_blocklisted += 1
            continue

        unsubscribed_lists = {lid for lid, st in sub["lists"] if st == "unsubscribed"}
        active_lists = {lid for lid, st in sub["lists"] if st != "unsubscribed"}
        target_lists = active_lists | (desired_lists - unsubscribed_lists)

        merged_attribs = dict(sub["attribs"])
        merged_attribs.update(attribs_update)

        if target_lists == active_lists and merged_attribs == sub["attribs"]:
            unchanged_count += 1
            continue

        updates.append(
            (
                sub["id"],
                email,
                sub["name"] or name,
                sub["status"],
                sorted(target_lists),
                merged_attribs,
            )
        )

    log.info(
        "Diff computed: to_create=%d to_update=%d unchanged=%d skipped_blocklisted=%d",
        len(creates),
        len(updates),
        unchanged_count,
        skipped_blocklisted,
    )

    if dry_run:
        log.info("[DRY-RUN] Skipping %d creates and %d updates.", len(creates), len(updates))
        return 0

    created_count = 0
    updated_count = 0
    error_count = 0

    def run_create(item: Tuple[str, str, List[int], Dict[str, Any]]) -> None:
        lm.create_subscriber(*item)

    def run_update(item: Tuple[int, str, str, str, List[int], Dict[str, Any]]) -> None:
        lm.update_subscriber(*item)

    if creates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(run_create, item): item[0] for item in creates}
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                    created_count += 1
                    if created_count % 2500 == 0:
                        log.info("Progress: created %d / %d subscribers...", created_count, len(creates))
                except Exception as exc:
                    error_count += 1
                    log.error("Failed to create %s: %s", futures[fut], exc)

    if updates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(run_update, item): item[1] for item in updates}
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                    updated_count += 1
                    if updated_count % 2500 == 0:
                        log.info("Progress: updated %d / %d subscribers...", updated_count, len(updates))
                except Exception as exc:
                    error_count += 1
                    log.error("Failed to update %s: %s", futures[fut], exc)

    log.info(
        "Sync complete: created=%d updated=%d unchanged=%d skipped_blocklisted=%d errors=%d total_upstream=%d",
        created_count,
        updated_count,
        unchanged_count,
        skipped_blocklisted,
        error_count,
        len(all_emails),
    )
    return 1 if error_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
