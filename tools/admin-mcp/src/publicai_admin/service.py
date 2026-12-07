"""Unified Public AI super-admin service joining Lago billing & Zuplo API keys."""

from __future__ import annotations

from typing import Any

from .config import AdminConfig
from .lago import LagoClient, LagoError
from .models import (
    PLAN_TIERS,
    GiftCreditsResult,
    LagoCustomerSummary,
    PlanTier,
    SetTierResult,
    UnifiedUserProfile,
    ZuploBucketInfo,
    ZuploConsumerSummary,
)
from .zuplo import ZuploClient, ZuploError


class UserNotFoundError(LookupError):
    """Raised when no user matches the provided email or UUID."""


class AmbiguousUserError(ValueError):
    """Raised when a mutation target matches multiple users."""

    def __init__(self, query: str, matches: list[UnifiedUserProfile]) -> None:
        self.query = query
        self.matches = matches
        options = "; ".join(
            f"{m.email or '<no-email>'} (id={m.user_id or '<unknown>'})"
            for m in matches[:10]
        )
        super().__init__(
            f"Multiple users ({len(matches)}) matched {query!r}: {options}. "
            "Please specify the exact email address or user UUID."
        )


class SafetyLimitError(ValueError):
    """Raised when an admin action violates a configured safety limit."""


class AdminService:
    """High-level orchestration layer shared by the Python library, CLI, and MCP server."""

    def __init__(
        self,
        config: AdminConfig,
        *,
        lago: LagoClient | None = None,
        zuplo: ZuploClient | None = None,
    ) -> None:
        self.config = config
        self._owns_lago = lago is None
        self._owns_zuplo = zuplo is None
        self.lago = lago or LagoClient(config)
        self.zuplo = zuplo or ZuploClient(config)

    def close(self) -> None:
        if self._owns_lago:
            self.lago.close()
        if self._owns_zuplo:
            self.zuplo.close()

    def __enter__(self) -> "AdminService":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def get_status(self) -> dict[str, Any]:
        """Return safe environment diagnostics including resolved Zuplo bucket (if configured)."""
        status = self.config.safe_status()
        if self.config.zuplo_api_key:
            try:
                status["zuplo_resolved_bucket"] = self.zuplo.resolve_bucket()
            except ZuploError as exc:
                status["zuplo_resolved_bucket"] = None
                status["zuplo_bucket_error"] = str(exc)
        else:
            status["zuplo_resolved_bucket"] = self.config.zuplo_bucket_override
        return status

    def list_zuplo_buckets(self) -> list[ZuploBucketInfo]:
        return self.zuplo.list_buckets()

    def lookup_users(
        self,
        query: str,
        *,
        include_transactions: bool = False,
    ) -> list[UnifiedUserProfile]:
        """Search Lago and Zuplo by email, partial email, or UUID and join profiles."""
        cleaned = query.strip()
        if not cleaned:
            raise ValueError("Search query cannot be empty.")

        lago_customers = self.lago.search_customers(cleaned)
        zuplo_consumers = self.zuplo.search_consumers(cleaned)

        lago_by_id: dict[str, dict[str, Any]] = {
            str(c["external_id"]): c for c in lago_customers if c.get("external_id")
        }
        zuplo_by_id: dict[str, ZuploConsumerSummary] = {
            c.subject: c for c in zuplo_consumers
        }

        # Cross-enrich: fetch missing Zuplo consumers for Lago customers
        for ext_id, cust in list(lago_by_id.items()):
            if ext_id not in zuplo_by_id:
                consumer = self.zuplo.get_consumer(ext_id)
                if consumer is not None:
                    zuplo_by_id[consumer.subject] = consumer
                elif cust.get("email"):
                    for by_email in self.zuplo.get_consumers_by_manager_email(
                        str(cust["email"])
                    ):
                        zuplo_by_id.setdefault(by_email.subject, by_email)

        # Cross-enrich: fetch missing Lago customers for Zuplo consumers
        for subject in list(zuplo_by_id.keys()):
            if subject not in lago_by_id:
                cust = self.lago.get_customer(subject)
                if cust and cust.get("external_id"):
                    lago_by_id[str(cust["external_id"])] = cust

        # Join by canonical UUID (Lago external_id == Zuplo consumer Subject)
        all_ids = list(dict.fromkeys([*lago_by_id.keys(), *zuplo_by_id.keys()]))
        profiles: list[UnifiedUserProfile] = []

        for uid in all_ids:
            raw_lago = lago_by_id.get(uid)
            zuplo_summary = zuplo_by_id.get(uid)
            lago_summary: LagoCustomerSummary | None = None
            warnings: list[str] = []

            if raw_lago is not None:
                lago_summary = self.lago.build_customer_summary(
                    raw_lago,
                    include_transactions=include_transactions,
                )
                if lago_summary.prepaid_wallet is None:
                    warnings.append("Customer exists in Lago but has no wallet yet.")
            else:
                warnings.append(
                    "Consumer exists in Zuplo but has no matching Lago customer record "
                    "(user may not have opened billing/wallet yet)."
                )

            if zuplo_summary is None:
                warnings.append(
                    "Customer exists in Lago but has no matching Zuplo API key consumer."
                )

            emails: list[str] = []
            if lago_summary and lago_summary.email:
                emails.append(lago_summary.email)
            if zuplo_summary:
                for mgr in zuplo_summary.managers:
                    if mgr.lower() not in {e.lower() for e in emails}:
                        emails.append(mgr)

            primary_email = emails[0] if emails else None
            display_name = (
                (lago_summary.name if lago_summary else None)
                or (zuplo_summary.description if zuplo_summary else None)
            )

            profiles.append(
                UnifiedUserProfile(
                    environment=self.config.environment,
                    user_id=uid,
                    email=primary_email,
                    all_emails=emails,
                    display_name=display_name,
                    lago=lago_summary,
                    zuplo=zuplo_summary,
                    warnings=warnings,
                )
            )

        needle = cleaned.lower()

        def _sort_key(profile: UnifiedUserProfile) -> tuple[int, str, str]:
            exact_id = 0 if (profile.user_id or "").lower() == needle else 1
            exact_email = (
                0
                if any(e.lower() == needle for e in profile.all_emails)
                else 1
            )
            return (min(exact_id, exact_email), (profile.email or "~").lower(), profile.user_id or "")

        profiles.sort(key=_sort_key)
        return profiles

    def resolve_single_user(
        self,
        identifier: str,
        *,
        include_transactions: bool = False,
    ) -> UnifiedUserProfile:
        """Resolve an exact email or user UUID to a single unambiguous UnifiedUserProfile."""
        matches = self.lookup_users(identifier, include_transactions=include_transactions)
        if not matches:
            raise UserNotFoundError(
                f"No user found matching {identifier!r} in {self.config.environment}."
            )
        if len(matches) == 1:
            return matches[0]

        needle = identifier.strip().lower()
        exact = [
            m
            for m in matches
            if (m.user_id and m.user_id.lower() == needle)
            or any(e.lower() == needle for e in m.all_emails)
        ]
        if len(exact) == 1:
            return exact[0]

        raise AmbiguousUserError(identifier, matches)

    def gift_credits(
        self,
        identifier: str,
        amount_usd: float,
        *,
        reason: str = "Admin Credit Gift",
        confirm: bool = False,
    ) -> GiftCreditsResult:
        """Gift prepaid credits to a user's Lago wallet and verify the updated balance.

        When `confirm=False`, performs a read-only dry-run preview without mutating Lago.
        """
        amount = round(float(amount_usd), 2)
        if amount <= 0:
            raise SafetyLimitError("Gift amount must be greater than $0.00.")
        if amount > self.config.max_gift_usd:
            raise SafetyLimitError(
                f"Requested gift of ${amount:.2f} exceeds PUBLICAI_MAX_GIFT_USD "
                f"(${self.config.max_gift_usd:.2f}). Raise PUBLICAI_MAX_GIFT_USD "
                "explicitly if this large gift is intentional."
            )

        profile = self.resolve_single_user(identifier)
        if profile.lago is None or profile.lago.prepaid_wallet is None:
            raise LagoError(
                f"User {profile.email or profile.user_id} does not have an active "
                f"Lago prepaid credits wallet in {self.config.environment}."
            )

        wallet = profile.lago.prepaid_wallet
        balance_before = wallet.credits_ongoing_balance
        expected_after = round(balance_before + amount, 4)

        if not confirm:
            return GiftCreditsResult(
                environment=self.config.environment,
                dry_run=True,
                user_id=profile.lago.external_id,
                email=profile.email,
                wallet_id=wallet.wallet_id,
                wallet_name=wallet.name,
                currency=wallet.currency,
                amount_gifted=amount,
                reason=reason,
                balance_before=balance_before,
                balance_after=balance_before,
                expected_balance_after=expected_after,
                verified=False,
                message=(
                    f"DRY RUN [{self.config.environment.upper()}]: Ready to gift "
                    f"${amount:.2f} {wallet.currency} to {profile.email or profile.lago.external_id} "
                    f"(wallet '{wallet.name}', current balance ${balance_before:.2f} -> "
                    f"expected ${expected_after:.2f}). Re-run with confirm=True to execute."
                ),
            )

        tx = self.lago.gift_credits(
            wallet.wallet_id,
            amount,
            transaction_name=reason,
        )

        # Re-fetch wallet from Lago to verify the new balance
        refreshed_wallets = self.lago.get_wallets(profile.lago.external_id)
        refreshed_raw = next(
            (w for w in refreshed_wallets if str(w.get("lago_id")) == wallet.wallet_id),
            None,
        ) or self.lago.select_prepaid_wallet(refreshed_wallets)

        if refreshed_raw is not None:
            raw_bal = refreshed_raw.get("credits_ongoing_balance")
            if raw_bal is None:
                raw_bal = refreshed_raw.get("credits_balance")
            balance_after = round(float(raw_bal), 4) if raw_bal is not None else expected_after
        else:
            balance_after = expected_after

        verified = balance_after >= round(balance_before + amount - 0.01, 4)
        tx_id = str(tx.get("lago_id", "")) or None
        tx_status = tx.get("status")

        return GiftCreditsResult(
            environment=self.config.environment,
            dry_run=False,
            user_id=profile.lago.external_id,
            email=profile.email,
            wallet_id=wallet.wallet_id,
            wallet_name=wallet.name,
            currency=wallet.currency,
            amount_gifted=amount,
            reason=reason,
            balance_before=balance_before,
            balance_after=balance_after,
            expected_balance_after=expected_after,
            verified=verified,
            transaction_id=tx_id,
            transaction_status=tx_status,
            message=(
                f"SUCCESS [{self.config.environment.upper()}]: Gifted ${amount:.2f} "
                f"{wallet.currency} to {profile.email or profile.lago.external_id}. "
                f"Wallet '{wallet.name}' balance: ${balance_before:.2f} -> ${balance_after:.2f} "
                f"(verified={verified}, tx={tx_id})."
            ),
        )

    def set_user_tier(
        self,
        identifier: str,
        tier: PlanTier,
        *,
        confirm: bool = False,
    ) -> SetTierResult:
        """Update a Zuplo consumer's `metadata.plan` rate-limit tier and verify the update.

        When `confirm=False`, performs a read-only dry-run preview without mutating Zuplo.
        """
        if tier not in PLAN_TIERS:
            raise ValueError(
                f"Invalid tier {tier!r}. Must be one of: {', '.join(PLAN_TIERS)}."
            )

        profile = self.resolve_single_user(identifier)
        if profile.zuplo is None:
            raise ZuploError(
                f"User {profile.email or profile.user_id} has no Zuplo API key consumer "
                f"in {self.config.environment}."
            )

        consumer = profile.zuplo
        previous_plan = consumer.plan
        new_rate_limit = PLAN_TIERS[tier]
        merged_preview = dict(consumer.metadata)
        merged_preview["plan"] = tier

        if not confirm:
            return SetTierResult(
                environment=self.config.environment,
                dry_run=True,
                user_id=consumer.subject,
                email=profile.email,
                bucket=consumer.bucket,
                previous_plan=previous_plan,
                new_plan=tier,
                new_rate_limit=new_rate_limit,
                metadata_before=dict(consumer.metadata),
                metadata_after=merged_preview,
                verified=False,
                message=(
                    f"DRY RUN [{self.config.environment.upper()}]: Ready to change "
                    f"{profile.email or consumer.subject} in Zuplo bucket '{consumer.bucket}' "
                    f"from plan '{previous_plan}' to '{tier}' "
                    f"({new_rate_limit.requests_per_window} req/{new_rate_limit.window_minutes}m). "
                    "Re-run with confirm=True to execute."
                ),
            )

        updated, previous_metadata = self.zuplo.update_consumer_plan(
            consumer.subject,
            tier,
        )
        verified = updated.plan == tier

        return SetTierResult(
            environment=self.config.environment,
            dry_run=False,
            user_id=updated.subject,
            email=profile.email,
            bucket=updated.bucket,
            previous_plan=previous_plan,
            new_plan=tier,
            new_rate_limit=new_rate_limit,
            metadata_before=previous_metadata,
            metadata_after=dict(updated.metadata),
            verified=verified,
            message=(
                f"SUCCESS [{self.config.environment.upper()}]: Updated "
                f"{profile.email or updated.subject} in Zuplo bucket '{updated.bucket}' "
                f"from '{previous_plan}' -> '{updated.plan}' "
                f"({new_rate_limit.requests_per_window} req/{new_rate_limit.window_minutes}m, "
                f"verified={verified})."
            ),
        )
