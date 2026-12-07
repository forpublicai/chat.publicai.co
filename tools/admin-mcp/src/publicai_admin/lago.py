"""Lago REST API client for super-admin user lookup and prepaid credit gifting."""

from __future__ import annotations

import re
from typing import Any

import httpx

from .config import AdminConfig
from .models import LagoCustomerSummary, LagoWalletSummary, WalletTransactionSummary

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class LagoError(RuntimeError):
    """Raised when a Lago API call fails."""


def _normalize_wallet_name(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class LagoClient:
    """Thin, typed client for Lago's v1 REST API."""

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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        self._config.require_lago_credentials()
        return {
            "Authorization": f"Bearer {self._config.lago_api_key}",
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
        url = f"{self._config.lago_api_url}{path}"
        try:
            response = self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            raise LagoError(f"Lago request {method} {path} failed: {exc}") from exc

        if allow_404 and response.status_code == 404:
            return None

        if response.is_error:
            detail = response.text[:500].strip()
            raise LagoError(
                f"Lago API error ({response.status_code}) on {method} {path}: {detail}"
            )

        return response.json()

    def get_customer(self, external_id: str) -> dict[str, Any] | None:
        """Fetch a single Lago customer by external_id, or None if not found."""
        data = self._request(
            "GET",
            f"/api/v1/customers/{external_id}",
            allow_404=True,
        )
        if not data:
            return None
        return data.get("customer")

    def search_customers(
        self,
        query: str,
        *,
        per_page: int = 100,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """Search Lago customers by exact/partial email, name, or external_id.

        Uses Lago's `search_term` parameter and applies client-side substring filtering
        so partial matches also work reliably against older self-hosted Lago versions.
        """
        cleaned = query.strip()
        if not cleaned:
            return []

        found_by_ext_id: dict[str, dict[str, Any]] = {}

        if _UUID_RE.match(cleaned):
            direct = self.get_customer(cleaned)
            if direct and direct.get("external_id"):
                found_by_ext_id[direct["external_id"]] = direct

        needle = cleaned.lower()
        for page in range(1, max_pages + 1):
            data = self._request(
                "GET",
                "/api/v1/customers",
                params={
                    "search_term": cleaned,
                    "per_page": per_page,
                    "page": page,
                },
            )
            customers = (data or {}).get("customers") or []
            for cust in customers:
                ext_id = cust.get("external_id")
                if not ext_id:
                    continue
                email = (cust.get("email") or "").lower()
                name = (cust.get("name") or "").lower()
                if (
                    needle in email
                    or needle in name
                    or needle in ext_id.lower()
                ):
                    found_by_ext_id[ext_id] = cust

            meta = (data or {}).get("meta") or {}
            next_page = meta.get("next_page")
            if not next_page or len(customers) < per_page:
                break

        return list(found_by_ext_id.values())

    def get_wallets(self, external_customer_id: str) -> list[dict[str, Any]]:
        """Return all wallets for a Lago customer (empty list if customer has none)."""
        data = self._request(
            "GET",
            "/api/v1/wallets",
            params={"external_customer_id": external_customer_id},
            allow_404=True,
        )
        if not data:
            return []
        return data.get("wallets") or []

    def get_wallet_transactions(
        self,
        wallet_id: str,
        *,
        limit: int = 10,
    ) -> list[WalletTransactionSummary]:
        """Return recent transactions for a wallet."""
        data = self._request(
            "GET",
            f"/api/v1/wallets/{wallet_id}/wallet_transactions",
            params={"per_page": limit, "page": 1},
            allow_404=True,
        )
        raw_txs = (data or {}).get("wallet_transactions") or []
        return [
            WalletTransactionSummary(
                lago_id=str(tx.get("lago_id", "")),
                transaction_type=tx.get("transaction_type"),
                transaction_status=tx.get("transaction_status"),
                status=tx.get("status"),
                amount=str(tx["amount"]) if tx.get("amount") is not None else None,
                credit_amount=(
                    str(tx["credit_amount"])
                    if tx.get("credit_amount") is not None
                    else None
                ),
                name=tx.get("name"),
                created_at=tx.get("created_at"),
            )
            for tx in raw_txs
        ]

    def select_prepaid_wallet(
        self,
        wallets: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Select the customer's active prepaid credits wallet.

        Matches `Prepaid Credits`, `prepaid_credits`, `perpaid_credits`, or the
        configured `LAGO_WALLET_NAME` (case/punctuation-insensitive), falling back
        to the first active wallet if renamed.
        """
        if not wallets:
            return None

        target_names = {
            _normalize_wallet_name(self._config.wallet_name),
            "prepaidcredits",
            "perpaidcredits",
        }
        active_wallets = [w for w in wallets if w.get("status") == "active"]
        pool = active_wallets or wallets

        for wallet in pool:
            if _normalize_wallet_name(str(wallet.get("name", ""))) in target_names:
                return wallet

        return active_wallets[0] if active_wallets else wallets[0]

    def build_customer_summary(
        self,
        customer: dict[str, Any],
        *,
        include_transactions: bool = False,
    ) -> LagoCustomerSummary:
        """Build a LagoCustomerSummary including the customer's prepaid wallet."""
        ext_id = str(customer["external_id"])
        wallets = self.get_wallets(ext_id)
        selected = self.select_prepaid_wallet(wallets)

        wallet_summary: LagoWalletSummary | None = None
        if selected is not None:
            wallet_id = str(selected["lago_id"])
            txs = (
                self.get_wallet_transactions(wallet_id)
                if include_transactions
                else []
            )
            ongoing_raw = selected.get("credits_ongoing_balance")
            settled_raw = selected.get("credits_balance")
            ongoing = _safe_float(
                ongoing_raw if ongoing_raw is not None else settled_raw,
                default=0.0,
            )
            settled = _safe_float(
                settled_raw if settled_raw is not None else ongoing_raw,
                default=ongoing,
            )
            wallet_summary = LagoWalletSummary(
                wallet_id=wallet_id,
                name=str(selected.get("name", "")),
                status=str(selected.get("status", "unknown")),
                currency=str(selected.get("currency", "USD")),
                rate_amount=str(selected.get("rate_amount", "1.0")),
                credits_ongoing_balance=round(ongoing, 4),
                credits_balance=round(settled, 4),
                consumed_credits=round(
                    _safe_float(selected.get("consumed_credits"), 0.0), 4
                ),
                ongoing_balance_cents=selected.get("ongoing_balance_cents"),
                recent_transactions=txs,
            )

        return LagoCustomerSummary(
            lago_id=customer.get("lago_id"),
            external_id=ext_id,
            email=customer.get("email"),
            name=customer.get("name"),
            currency=customer.get("currency"),
            created_at=customer.get("created_at"),
            prepaid_wallet=wallet_summary,
            all_wallet_names=[str(w.get("name", "")) for w in wallets],
        )

    def gift_credits(
        self,
        wallet_id: str,
        amount_usd: float,
        *,
        transaction_name: str = "Admin Credit Gift",
    ) -> dict[str, Any]:
        """Grant free (non-invoiced) prepaid credits to a Lago wallet.

        Uses `granted_credits` with `paid_credits: "0.0"` matching
        `platform.publicai.co/modules/wallet-topup.ts`.
        """
        if amount_usd <= 0:
            raise ValueError("amount_usd must be positive.")

        payload = {
            "wallet_transaction": {
                "wallet_id": wallet_id,
                "paid_credits": "0.0",
                "granted_credits": f"{amount_usd:.2f}",
                "name": transaction_name,
            }
        }
        data = self._request("POST", "/api/v1/wallet_transactions", json_body=payload)
        txs = (data or {}).get("wallet_transactions") or []
        if not txs:
            raise LagoError("Lago returned no wallet_transactions after top-up request.")
        return txs[0]
