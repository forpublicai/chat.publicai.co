"""Zuplo Developer API client for managing API consumer rate-limit tiers.

Hardcoded to account `maroon_confused_gopher` and project
`dev-portal-with-api-keys` (configured via `AdminConfig`), defaulting to
production unless explicitly overridden to staging.

Security note: this client NEVER requests raw API key values (`include-api-keys=false`).
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx

from .config import AdminConfig
from .models import PLAN_TIERS, PlanTier, ZuploBucketInfo, ZuploConsumerSummary

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class ZuploError(RuntimeError):
    """Raised when a Zuplo Developer API call fails or bucket resolution is ambiguous."""


def _extract_manager_emails(consumer: dict[str, Any]) -> list[str]:
    emails: list[str] = []
    for manager in consumer.get("managers") or []:
        if isinstance(manager, dict) and manager.get("email"):
            emails.append(str(manager["email"]))
        elif isinstance(manager, str) and "@" in manager:
            emails.append(manager)
    tag_email = (consumer.get("tags") or {}).get("email")
    if tag_email and str(tag_email).lower() not in {e.lower() for e in emails}:
        emails.append(str(tag_email))
    return emails


def _to_consumer_summary(consumer: dict[str, Any], bucket: str) -> ZuploConsumerSummary:
    metadata = dict(consumer.get("metadata") or {})
    plan = str(metadata.get("plan") or "free")
    rate_limit = PLAN_TIERS.get(plan)  # type: ignore[arg-type]
    return ZuploConsumerSummary(
        id=consumer.get("id"),
        subject=str(consumer["name"]),
        description=consumer.get("description"),
        managers=_extract_manager_emails(consumer),
        plan=plan,
        rate_limit=rate_limit,
        metadata=metadata,
        tags=dict(consumer.get("tags") or {}),
        bucket=bucket,
    )


class ZuploClient:
    """Thin, typed client for Zuplo's Key Bucket & Consumer Developer API."""

    def __init__(
        self,
        config: AdminConfig,
        *,
        http_client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._config = config
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout)
        self._resolved_bucket: str | None = config.zuplo_bucket_override

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        self._config.require_zuplo_credentials()
        return {
            "Authorization": f"Bearer {self._config.zuplo_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        url = f"{self._config.zuplo_api_base}{path}"
        try:
            response = self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            raise ZuploError(f"Zuplo request {method} {path} failed: {exc}") from exc

        if allow_404 and response.status_code == 404:
            return None

        if response.is_error:
            detail = response.text[:500].strip()
            raise ZuploError(
                f"Zuplo API error ({response.status_code}) on {method} {path}: {detail}"
            )

        return response.json()

    def list_buckets(self) -> list[ZuploBucketInfo]:
        """List all API key buckets in account `maroon_confused_gopher`."""
        account = quote(self._config.zuplo_account_name, safe="")
        buckets: list[ZuploBucketInfo] = []
        offset = 0
        limit = 100

        while True:
            data = self._request(
                "GET",
                f"/accounts/{account}/key-buckets",
                params={"limit": limit, "offset": offset},
            )
            page_items = (data or {}).get("data") or []
            for item in page_items:
                buckets.append(
                    ZuploBucketInfo(
                        id=str(item.get("id", "")),
                        name=str(item.get("name", "")),
                        description=item.get("description"),
                        tags=dict(item.get("tags") or {}),
                    )
                )
            total = (data or {}).get("total", len(buckets))
            offset += len(page_items)
            if not page_items or offset >= total:
                break

        return buckets

    def resolve_bucket(self) -> str:
        """Resolve the Zuplo key bucket for `dev-portal-with-api-keys` + active env."""
        if self._resolved_bucket:
            return self._resolved_bucket

        buckets = self.list_buckets()
        project = self._config.zuplo_project_name.lower()
        env = self._config.environment

        def _searchable(b: ZuploBucketInfo) -> str:
            parts = [b.name, b.description or ""]
            parts.extend(f"{k}={v}" for k, v in b.tags.items())
            return " ".join(parts).lower()

        project_buckets = [b for b in buckets if project in _searchable(b)]
        candidates = project_buckets or buckets

        if env == "production":
            positive = ("production", "prod", "main", "live")
            negative = ("staging", "stage", "preview", "working-copy", "dev-", "-dev", "test")
        else:
            positive = ("staging", "stage", "preview")
            negative = ("production", "prod", "main", "live")

        scored: list[tuple[int, ZuploBucketInfo]] = []
        for bucket in candidates:
            haystack = _searchable(bucket)
            score = 0
            if project in haystack:
                score += 10
            if any(tok in haystack for tok in positive):
                score += 5
            if any(tok in haystack for tok in negative):
                score -= 10
            scored.append((score, bucket))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        best = [b for s, b in scored if s > 0 and s == scored[0][0]]

        if len(best) == 1:
            self._resolved_bucket = best[0].name
            return self._resolved_bucket

        # If exactly one bucket matched the project name and none had env tags, use it only if unique.
        if len(project_buckets) == 1 and env == "production":
            self._resolved_bucket = project_buckets[0].name
            return self._resolved_bucket

        env_var = (
            "ZUPLO_STAGING_BUCKET_NAME"
            if env == "staging"
            else "ZUPLO_BUCKET_NAME"
        )
        available = ", ".join(f"{b.name} ({b.id})" for b in buckets) or "<none>"
        raise ZuploError(
            f"Could not unambiguously resolve Zuplo key bucket for project "
            f"'{self._config.zuplo_project_name}' in environment '{env}'. "
            f"Available buckets in '{self._config.zuplo_account_name}': {available}. "
            f"Set {env_var} in tools/admin-mcp/.env (or your shell) to pin the exact bucket."
        )

    def _consumers_base_path(self) -> tuple[str, str]:
        bucket = self.resolve_bucket()
        account = quote(self._config.zuplo_account_name, safe="")
        bucket_enc = quote(bucket, safe="")
        return bucket, f"/accounts/{account}/key-buckets/{bucket_enc}/consumers"

    def get_consumer(self, subject: str) -> ZuploConsumerSummary | None:
        """Fetch a single consumer by Subject (`name`, UUID)."""
        bucket, base_path = self._consumers_base_path()
        subject_enc = quote(subject.strip(), safe="")
        data = self._request(
            "GET",
            f"{base_path}/{subject_enc}",
            params={"include-managers": "true", "include-api-keys": "false"},
            allow_404=True,
        )
        if not data:
            return None
        return _to_consumer_summary(data, bucket)

    def get_consumers_by_manager_email(self, email: str) -> list[ZuploConsumerSummary]:
        """Exact lookup by Zuplo key manager email."""
        bucket, base_path = self._consumers_base_path()
        data = self._request(
            "GET",
            base_path,
            params={
                "manager-email": email.strip(),
                "include-managers": "true",
                "include-api-keys": "false",
            },
        )
        items = (data or {}).get("data") or []
        return [_to_consumer_summary(item, bucket) for item in items]

    def search_consumers(
        self,
        query: str,
        *,
        max_pages: int = 10,
        page_size: int = 1000,
    ) -> list[ZuploConsumerSummary]:
        """Search Zuplo consumers by exact email, partial email, or Subject UUID."""
        cleaned = query.strip()
        if not cleaned:
            return []

        bucket, base_path = self._consumers_base_path()
        results: dict[str, ZuploConsumerSummary] = {}

        if _UUID_RE.match(cleaned):
            direct = self.get_consumer(cleaned)
            if direct is not None:
                results[direct.subject] = direct
                return list(results.values())

        if "@" in cleaned:
            for item in self.get_consumers_by_manager_email(cleaned):
                results[item.subject] = item

        # Paginate through bucket consumers for partial/substring email & description search
        needle = cleaned.lower()
        offset = 0
        for _ in range(max_pages):
            data = self._request(
                "GET",
                base_path,
                params={
                    "limit": page_size,
                    "offset": offset,
                    "include-managers": "true",
                    "include-api-keys": "false",
                },
            )
            items = (data or {}).get("data") or []
            for raw in items:
                summary = _to_consumer_summary(raw, bucket)
                haystacks = [
                    summary.subject.lower(),
                    (summary.description or "").lower(),
                    *[m.lower() for m in summary.managers],
                ]
                if any(needle in h for h in haystacks):
                    results[summary.subject] = summary

            total = (data or {}).get("total", offset + len(items))
            offset += len(items)
            if not items or len(items) < page_size or offset >= total:
                break

        return list(results.values())

    def update_consumer_plan(
        self,
        subject: str,
        tier: PlanTier,
    ) -> tuple[ZuploConsumerSummary, dict[str, Any]]:
        """Merge `{"plan": tier}` into a consumer's metadata and PATCH Zuplo.

        Returns `(updated_consumer, previous_metadata)`.
        """
        if tier not in PLAN_TIERS:
            raise ValueError(
                f"Invalid tier {tier!r}. Allowed tiers: {', '.join(PLAN_TIERS)}."
            )

        existing = self.get_consumer(subject)
        if existing is None:
            raise ZuploError(
                f"Zuplo consumer '{subject}' not found in bucket '{self.resolve_bucket()}'."
            )

        previous_metadata = dict(existing.metadata)
        merged_metadata = dict(existing.metadata)
        merged_metadata["plan"] = tier

        bucket, base_path = self._consumers_base_path()
        subject_enc = quote(subject.strip(), safe="")
        self._request(
            "PATCH",
            f"{base_path}/{subject_enc}",
            json_body={"metadata": merged_metadata},
        )

        # Re-fetch consumer to verify the new metadata is live in Zuplo
        refreshed = self.get_consumer(subject)
        if refreshed is None:
            raise ZuploError(
                f"Consumer '{subject}' could not be re-fetched after PATCH verification."
            )
        return refreshed, previous_metadata
