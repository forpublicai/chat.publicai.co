#!/usr/bin/env python3
"""
Hourly user synchronization from AWS Cognito and Auth0 into Listmonk.

- Filters for verified users only (when VERIFIED_ONLY=true, the default).
- Deduplicates users by lowercased email across Cognito and Auth0.
- Preserves existing subscriber opt-outs (never re-enables blocklisted users
  and never re-subscribes a user to a list they unsubscribed from).
"""

import gzip
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set

import boto3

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
) -> Dict[str, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_body}") from exc


def fetch_cognito_users(pool_id: str, region: str, verified_only: bool) -> Dict[str, Dict[str, Any]]:
    """Fetch confirmed (and optionally email-verified) users from AWS Cognito."""
    if not pool_id or pool_id == PLACEHOLDER:
        log.warning("COGNITO_USER_POOL_ID not configured; skipping Cognito sync.")
        return {}

    client = boto3.client("cognito-idp", region_name=region)
    paginator = client.get_paginator("list_users")
    users: Dict[str, Dict[str, Any]] = {}
    scanned = 0

    for page in paginator.paginate(UserPoolId=pool_id):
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
    for _ in range(60):
        status_resp = http_json("GET", f"{base}/api/v2/jobs/{job_id}", headers=auth_headers)
        status = status_resp.get("status")
        if status == "completed":
            location = status_resp.get("location")
            break
        if status == "failed":
            raise RuntimeError(f"Auth0 export job {job_id} failed: {status_resp}")
        time.sleep(3)

    if not location:
        raise RuntimeError(f"Auth0 export job {job_id} timed out waiting for completion.")

    with urllib.request.urlopen(location, timeout=60) as resp:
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
        """Return existing subscribers keyed by lowercased email."""
        subscribers: Dict[str, Dict[str, Any]] = {}
        page = 1
        per_page = 500
        while True:
            resp = http_json(
                "GET",
                f"{self.base_url}/api/subscribers?page={page}&per_page={per_page}",
                headers=self.headers,
            )
            results = resp.get("data", {}).get("results", [])
            if not results:
                break
            for sub in results:
                email = (sub.get("email") or "").strip().lower()
                if email:
                    subscribers[email] = sub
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
    cognito_list_name = os.environ.get("COGNITO_LIST_NAME", "Chat Users (Cognito)")
    auth0_list_name = os.environ.get("AUTH0_LIST_NAME", "API Developers (Auth0)")

    log.info(
        "Starting Listmonk user sync (verified_only=%s, dry_run=%s)",
        verified_only,
        dry_run,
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

    # Merge by email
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

    created_count = 0
    updated_count = 0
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
            if dry_run:
                log.info("[DRY-RUN] Would create subscriber %s -> lists=%s", email, sorted(desired_lists))
            else:
                lm.create_subscriber(email, name, sorted(desired_lists), attribs_update)
            created_count += 1
            continue

        sub = existing[email]
        # Never touch blocklisted subscribers (respect opt-outs/bounces)
        if sub.get("status") == "blocklisted":
            skipped_blocklisted += 1
            continue

        current_list_statuses = {
            int(lst["id"]): lst.get("subscription_status", "")
            for lst in sub.get("lists", [])
        }
        # Preserve any list the user has explicitly unsubscribed from!
        unsubscribed_lists = {
            lid for lid, st in current_list_statuses.items() if st == "unsubscribed"
        }
        active_lists = {
            lid for lid, st in current_list_statuses.items() if st != "unsubscribed"
        }
        target_lists = active_lists | (desired_lists - unsubscribed_lists)

        merged_attribs = dict(sub.get("attribs") or {})
        merged_attribs.update(attribs_update)

        lists_changed = target_lists != active_lists
        attribs_changed = merged_attribs != (sub.get("attribs") or {})

        if not lists_changed and not attribs_changed:
            unchanged_count += 1
            continue

        if dry_run:
            log.info(
                "[DRY-RUN] Would update subscriber %s (id=%s) -> lists=%s",
                email,
                sub["id"],
                sorted(target_lists),
            )
        else:
            lm.update_subscriber(
                sub_id=int(sub["id"]),
                email=email,
                name=sub.get("name") or name,
                status=sub.get("status", "enabled"),
                list_ids=sorted(target_lists),
                attribs=merged_attribs,
            )
        updated_count += 1

    log.info(
        "Sync complete: created=%d updated=%d unchanged=%d skipped_blocklisted=%d total_upstream=%d",
        created_count,
        updated_count,
        unchanged_count,
        skipped_blocklisted,
        len(all_emails),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
