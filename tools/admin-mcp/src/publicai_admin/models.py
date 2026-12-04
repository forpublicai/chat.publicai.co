"""Domain models and rate-limit tier definitions for Public AI admin operations."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PlanTier = Literal["free", "plus", "pro", "enterprise"]


class PlanTierInfo(BaseModel):
    """Rate-limit configuration for a Zuplo consumer plan tier.

    Mirrors `platform.publicai.co/modules/user-rate-limiter.ts`.
    """

    tier: PlanTier
    requests_per_window: int
    window_minutes: int
    limit_message: str


PLAN_TIERS: dict[PlanTier, PlanTierInfo] = {
    "free": PlanTierInfo(
        tier="free",
        requests_per_window=100,
        window_minutes=1,
        limit_message="Free plan: 100 requests/minute limit exceeded",
    ),
    "plus": PlanTierInfo(
        tier="plus",
        requests_per_window=200,
        window_minutes=1,
        limit_message="Plus plan: 200 requests/minute limit exceeded",
    ),
    "pro": PlanTierInfo(
        tier="pro",
        requests_per_window=300,
        window_minutes=1,
        limit_message="Pro plan: 300 requests/minute limit exceeded",
    ),
    "enterprise": PlanTierInfo(
        tier="enterprise",
        requests_per_window=10000,
        window_minutes=1,
        limit_message="Enterprise plan: 10,000 requests/minute limit exceeded",
    ),
}

VALID_TIERS: tuple[PlanTier, ...] = ("free", "plus", "pro", "enterprise")


class WalletTransactionSummary(BaseModel):
    lago_id: str
    transaction_type: str | None = None
    transaction_status: str | None = None
    status: str | None = None
    amount: str | None = None
    credit_amount: str | None = None
    name: str | None = None
    created_at: str | None = None


class LagoWalletSummary(BaseModel):
    wallet_id: str
    name: str
    status: str
    currency: str = "USD"
    rate_amount: str = "1.0"
    credits_ongoing_balance: float = Field(
        description="Current effective available credit balance (USD) including ongoing usage."
    )
    credits_balance: float = Field(
        description="Settled credit balance (USD)."
    )
    consumed_credits: float = 0.0
    ongoing_balance_cents: int | None = None
    recent_transactions: list[WalletTransactionSummary] = Field(default_factory=list)


class LagoCustomerSummary(BaseModel):
    lago_id: str | None = None
    external_id: str
    email: str | None = None
    name: str | None = None
    currency: str | None = None
    created_at: str | None = None
    prepaid_wallet: LagoWalletSummary | None = None
    all_wallet_names: list[str] = Field(default_factory=list)


class ZuploBucketInfo(BaseModel):
    id: str
    name: str
    description: str | None = None
    tags: dict[str, Any] = Field(default_factory=dict)


class ZuploConsumerSummary(BaseModel):
    id: str | None = None
    subject: str = Field(description="Zuplo consumer `name` (UUID), which maps to Lago `external_id`.")
    description: str | None = None
    managers: list[str] = Field(default_factory=list, description="Key manager email addresses.")
    plan: str = Field(default="free", description="Effective rate-limit plan from consumer metadata.")
    rate_limit: PlanTierInfo | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    tags: dict[str, Any] = Field(default_factory=dict)
    bucket: str


class UnifiedUserProfile(BaseModel):
    """Combined view of a Public AI user across Lago (billing) and Zuplo (API rate limits)."""

    environment: Literal["production", "staging"]
    user_id: str | None = Field(
        default=None,
        description="Canonical user UUID (Lago external_id / Zuplo consumer Subject).",
    )
    email: str | None = None
    all_emails: list[str] = Field(default_factory=list)
    display_name: str | None = None
    lago: LagoCustomerSummary | None = None
    zuplo: ZuploConsumerSummary | None = None
    warnings: list[str] = Field(default_factory=list)


class GiftCreditsResult(BaseModel):
    environment: Literal["production", "staging"]
    dry_run: bool
    user_id: str
    email: str | None = None
    wallet_id: str
    wallet_name: str
    currency: str = "USD"
    amount_gifted: float
    reason: str
    balance_before: float
    balance_after: float
    expected_balance_after: float
    verified: bool
    transaction_id: str | None = None
    transaction_status: str | None = None
    message: str


class SetTierResult(BaseModel):
    environment: Literal["production", "staging"]
    dry_run: bool
    user_id: str
    email: str | None = None
    bucket: str
    previous_plan: str
    new_plan: PlanTier
    new_rate_limit: PlanTierInfo
    metadata_before: dict[str, Any] = Field(default_factory=dict)
    metadata_after: dict[str, Any] = Field(default_factory=dict)
    verified: bool
    message: str
