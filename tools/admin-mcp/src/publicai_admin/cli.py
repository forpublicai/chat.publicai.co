"""Command-line interface for Public AI super-admin Lago & Zuplo operations.

Examples:
    publicai-admin status
    publicai-admin lookup strawbsai
    publicai-admin lookup test23@strawbsai.com --transactions
    publicai-admin gift test23@strawbsai.com 25 --reason "Hackathon credits"
    publicai-admin set-tier test23@strawbsai.com pro
    publicai-admin --staging lookup alice@example.com
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .config import AdminConfig, ConfigurationError
from .lago import LagoError
from .models import PLAN_TIERS, VALID_TIERS, UnifiedUserProfile
from .service import (
    AdminService,
    AmbiguousUserError,
    SafetyLimitError,
    UserNotFoundError,
)
from .zuplo import ZuploError


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def _print_profile(profile: UnifiedUserProfile) -> None:
    env_tag = profile.environment.upper()
    print(f"=== User [{env_tag}] ===")
    print(f"  User ID (Subject): {profile.user_id or '<none>'}")
    print(f"  Email:             {profile.email or '<none>'}")
    if len(profile.all_emails) > 1:
        print(f"  All Emails:        {', '.join(profile.all_emails)}")
    if profile.display_name:
        print(f"  Name:              {profile.display_name}")

    if profile.lago is not None:
        wallet = profile.lago.prepaid_wallet
        if wallet is not None:
            print(
                f"  Lago Wallet:       {wallet.name} ({wallet.status}) "
                f"[id={wallet.wallet_id}]"
            )
            print(
                f"  Prepaid Balance:   ${wallet.credits_ongoing_balance:.2f} {wallet.currency} "
                f"(settled: ${wallet.credits_balance:.2f}, consumed: ${wallet.consumed_credits:.2f})"
            )
            if wallet.recent_transactions:
                print("  Recent Transactions:")
                for tx in wallet.recent_transactions:
                    print(
                        f"    - {tx.created_at or '?'} | {tx.transaction_type or '?'} "
                        f"({tx.transaction_status or tx.status or '?'}) | "
                        f"credits={tx.credit_amount or tx.amount or '?'} | {tx.name or ''}"
                    )
        else:
            print("  Lago Wallet:       <no prepaid wallet found>")
    else:
        print("  Lago:              <not found>")

    if profile.zuplo is not None:
        rl = profile.zuplo.rate_limit
        rl_desc = (
            f"{rl.requests_per_window} req/{rl.window_minutes}m"
            if rl
            else "custom/unknown"
        )
        print(f"  Zuplo Bucket:      {profile.zuplo.bucket}")
        print(f"  API Tier:          {profile.zuplo.plan} ({rl_desc})")
        print(f"  Key Managers:      {', '.join(profile.zuplo.managers) or '<none>'}")
        print(f"  Metadata:          {json.dumps(profile.zuplo.metadata)}")
    else:
        print("  Zuplo:             <not found>")

    for warning in profile.warnings:
        print(f"  [!] Warning:       {warning}")
    print()


def _prompt_confirm(prompt_text: str) -> bool:
    if not sys.stdin.isatty():
        print(
            "Refusing to mutate without confirmation in non-interactive mode. "
            "Pass --yes to confirm or --dry-run to preview.",
            file=sys.stderr,
        )
        return False
    try:
        answer = input(f"{prompt_text} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="publicai-admin",
        description="Public AI super-admin CLI for Lago prepaid credits & Zuplo API rate-limit tiers.",
    )
    parser.add_argument(
        "--staging",
        action="store_true",
        help="Target staging instead of production (overrides PUBLICAI_ADMIN_ENV).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output machine-readable JSON.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show active environment, URLs, and resolved Zuplo bucket.")
    sub.add_parser("buckets", help="List all Zuplo key buckets in maroon_confused_gopher.")
    sub.add_parser("tiers", help="List available Zuplo API rate-limit tiers.")

    p_lookup = sub.add_parser(
        "lookup",
        help="Search a user by exact/partial email or UUID across Lago and Zuplo.",
    )
    p_lookup.add_argument("query", help="Email address, partial email, or user UUID.")
    p_lookup.add_argument(
        "--transactions",
        action="store_true",
        help="Include recent Lago wallet transactions.",
    )

    p_gift = sub.add_parser(
        "gift",
        help="Gift free (granted) prepaid credits to a user's Lago wallet.",
    )
    p_gift.add_argument("identifier", help="Exact user email or user UUID.")
    p_gift.add_argument("amount", type=float, help="USD amount to gift (e.g. 10 or 100).")
    p_gift.add_argument(
        "--reason",
        default="Admin Credit Gift",
        help="Transaction description in Lago (default: 'Admin Credit Gift').",
    )
    p_gift.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview without applying changes.",
    )
    p_gift.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt.",
    )

    p_tier = sub.add_parser(
        "set-tier",
        help="Update a user's Zuplo API rate-limit plan tier.",
    )
    p_tier.add_argument("identifier", help="Exact user email or user UUID.")
    p_tier.add_argument(
        "tier",
        choices=list(VALID_TIERS),
        help="Target rate-limit tier.",
    )
    p_tier.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview without applying changes.",
    )
    p_tier.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    env_override = "staging" if args.staging else None
    try:
        config = AdminConfig.from_env(env_override=env_override)
        with AdminService(config) as svc:
            if args.command == "status":
                status = svc.get_status()
                if args.as_json:
                    _print_json(status)
                else:
                    for key, val in status.items():
                        print(f"{key}: {val}")
                return 0

            if args.command == "tiers":
                if args.as_json:
                    _print_json([info.model_dump() for info in PLAN_TIERS.values()])
                else:
                    for info in PLAN_TIERS.values():
                        print(
                            f"{info.tier:10s}  {info.requests_per_window:>6d} req / "
                            f"{info.window_minutes}m  ({info.limit_message})"
                        )
                return 0

            if args.command == "buckets":
                buckets = svc.list_zuplo_buckets()
                if args.as_json:
                    _print_json([b.model_dump() for b in buckets])
                else:
                    print(
                        f"Zuplo buckets in account '{config.zuplo_account_name}' "
                        f"(project '{config.zuplo_project_name}'):"
                    )
                    for b in buckets:
                        desc = f" — {b.description}" if b.description else ""
                        print(f"  - {b.name}  [id={b.id}]{desc}")
                return 0

            if args.command == "lookup":
                profiles = svc.lookup_users(
                    args.query,
                    include_transactions=args.transactions,
                )
                if args.as_json:
                    _print_json([p.model_dump() for p in profiles])
                else:
                    if not profiles:
                        print(
                            f"No users found matching {args.query!r} in {config.environment}."
                        )
                        return 1
                    print(f"Found {len(profiles)} user(s) in {config.environment}:\n")
                    for profile in profiles:
                        _print_profile(profile)
                return 0

            if args.command == "gift":
                preview = svc.gift_credits(
                    args.identifier,
                    args.amount,
                    reason=args.reason,
                    confirm=False,
                )
                if args.dry_run:
                    if args.as_json:
                        _print_json(preview.model_dump())
                    else:
                        print(preview.message)
                    return 0

                if not args.yes:
                    print(preview.message)
                    if not _prompt_confirm("Proceed with gifting these credits?"):
                        print("Aborted.")
                        return 1

                result = svc.gift_credits(
                    args.identifier,
                    args.amount,
                    reason=args.reason,
                    confirm=True,
                )
                if args.as_json:
                    _print_json(result.model_dump())
                else:
                    print(result.message)
                return 0 if result.verified else 2

            if args.command == "set-tier":
                preview = svc.set_user_tier(
                    args.identifier,
                    args.tier,
                    confirm=False,
                )
                if args.dry_run:
                    if args.as_json:
                        _print_json(preview.model_dump())
                    else:
                        print(preview.message)
                    return 0

                if not args.yes:
                    print(preview.message)
                    if not _prompt_confirm("Proceed with updating this user's API tier?"):
                        print("Aborted.")
                        return 1

                result = svc.set_user_tier(
                    args.identifier,
                    args.tier,
                    confirm=True,
                )
                if args.as_json:
                    _print_json(result.model_dump())
                else:
                    print(result.message)
                return 0 if result.verified else 2

    except (
        ConfigurationError,
        UserNotFoundError,
        AmbiguousUserError,
        SafetyLimitError,
        LagoError,
        ZuploError,
        ValueError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
