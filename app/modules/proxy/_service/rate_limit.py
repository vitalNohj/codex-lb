from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, cast

from app.core import usage as usage_core
from app.core.config.background_jobs import resolve_background_job_toggle
from app.core.config.settings_cache import get_settings_cache
from app.core.openai.model_registry import get_model_registry
from app.core.usage.quota import pool_quota_exhaustion
from app.core.usage.types import UsageWindowRow
from app.db.models import Account, UsageHistory
from app.db.session import detach_session_objects
from app.modules.accounts.background_repository import BackgroundAccountsRepository
from app.modules.proxy._load_balancer.model_eligibility import (
    _filter_accounts_for_model,
    _gated_limit_name_for_model,
    _mapped_model_has_registry_entry,
)
from app.modules.proxy._load_balancer.types import AccountRoutingObservation
from app.modules.proxy.helpers import (
    _credits_headers,
    _credits_snapshot,
    _plan_type_for_accounts,
    _rate_limit_details,
    _rate_limit_headers,
    _select_accounts_for_limits,
    _summarize_window,
    _window_snapshot,
)
from app.modules.proxy.rate_limit_cache import get_rate_limit_headers_cache
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories
from app.modules.proxy.types import (
    AdditionalRateLimitData,
    RateLimitStatusDetailsData,
    RateLimitStatusPayloadData,
    RateLimitWindowSnapshotData,
)
from app.modules.rate_limit_reset_credits.automatic import automatic_redeem_candidate
from app.modules.rate_limit_reset_credits.redeem_coordination import get_pinned_redeem_credit_id
from app.modules.rate_limit_reset_credits.store import get_rate_limit_reset_credits_store
from app.modules.usage.additional_quota_keys import get_additional_display_label_for_quota_key
from app.modules.usage.background_repository import BackgroundAdditionalUsageRepository, BackgroundUsageRepository
from app.modules.usage.mappers import usage_history_to_window_row
from app.modules.usage.updater import UsageUpdater

if TYPE_CHECKING:
    from app.modules.proxy.load_balancer import LoadBalancer, RuntimeState


class _RateLimitServiceProtocol(Protocol):
    _repo_factory: ProxyRepoFactory
    _load_balancer: LoadBalancer


def _has_available_usage_account(
    *,
    primary_rows: list[UsageWindowRow],
    secondary_rows: list[UsageWindowRow],
    monthly_rows: list[UsageWindowRow],
    account_map: Mapping[str, Account],
) -> bool:
    rows_by_window = {
        "primary": primary_rows,
        "secondary": secondary_rows,
        "monthly": monthly_rows,
    }
    rows_by_account: dict[str, dict[str, UsageWindowRow]] = {}
    for window, rows in rows_by_window.items():
        for row in rows:
            rows_by_account.setdefault(row.account_id, {})[window] = row

    for account_id, account in account_map.items():
        account_rows = rows_by_account.get(account_id)
        if not account_rows:
            continue

        known_applicable_used_percents = [
            float(row.used_percent)
            for window, row in account_rows.items()
            if usage_core.capacity_for_plan(account.plan_type, window) is not None and row.used_percent is not None
        ]
        if known_applicable_used_percents and all(
            used_percent < 100.0 for used_percent in known_applicable_used_percents
        ):
            return True

    return False


def _summarize_usage_header_window(
    rows: list[UsageWindowRow], account_map: dict[str, Account], window: str
) -> dict[str, str]:
    rows_by_account = {row.account_id: row for row in rows if row.used_percent is not None}
    if not rows_by_account:
        return {}

    # An unsampled account with nominal capacity counts as unused for this
    # display estimate, not as evidence that the account is available. Plans
    # without this window contribute no capacity. Neither case can prove full.
    bounded_rows = [
        replace(row, used_percent=min(100.0, max(0.0, float(row.used_percent or 0))))
        for row in rows_by_account.values()
    ]
    bounded_rows.extend(
        UsageWindowRow(account_id=account_id, used_percent=0.0, reset_at=None, window_minutes=None)
        for account_id in account_map.keys() - rows_by_account.keys()
    )
    summary = usage_core.summarize_usage_window(bounded_rows, account_map, window)
    # A full weighted window does not prove when the pool can serve a turn.
    # Report exhaustion separately, using all accounts and blocking windows.
    if summary.used_percent is not None and summary.used_percent >= 100.0:
        return {}
    return _rate_limit_headers(
        window,
        used_percent=summary.used_percent,
        window_minutes=summary.window_minutes,
        reset_at=summary.reset_at,
    )


def _first_pool_usage_reset(
    rows_by_window: Mapping[str, list[UsageWindowRow]], account_map: Mapping[str, Account]
) -> tuple[str, UsageWindowRow] | None:
    blocked_by_account: dict[str, list[tuple[str, UsageWindowRow]]] = {account_id: [] for account_id in account_map}
    for window, rows in rows_by_window.items():
        for row in rows:
            if (
                row.used_percent is not None
                and row.used_percent >= 100.0
                and (usage_core.capacity_for_plan(account_map[row.account_id].plan_type, window) or 0) > 0
            ):
                blocked_by_account[row.account_id].append((window, row))
    exhaustion = pool_quota_exhaustion(blocked_by_account.values(), reset_at=lambda entry: entry[1].reset_at)
    if exhaustion is None or exhaustion.first_recovery is None:
        return None
    # Retain the actual blocking row so the duration and deadline agree.
    return exhaustion.first_recovery[1]


async def _has_ready_reset_credit(candidates: list[tuple[str, str]]) -> bool:
    if not candidates:
        return False
    settings = await get_settings_cache().get()
    if not settings.auto_redeem_reset_credits_before_expiry or not resolve_background_job_toggle(
        settings, "rate_limit_reset_credits_refresh_enabled"
    ):
        return False
    for account_id, request_id in candidates:
        # A pin is an idempotency record, not an available credit. The
        # scheduler does not make another automatic attempt for this key.
        if await get_pinned_redeem_credit_id(account_id, request_id) is None:
            return True
    return False


class _RateLimitMixin:
    async def account_routing_observation(self, account_id: str) -> AccountRoutingObservation:
        proxy = cast(_RateLimitServiceProtocol, self)
        return await proxy._load_balancer.account_routing_observation(account_id)

    def account_runtime_snapshot(self) -> dict[str, RuntimeState]:
        proxy = cast(_RateLimitServiceProtocol, self)
        balancer = proxy._load_balancer
        return balancer.account_runtime_snapshot(routing_tunables=balancer.current_routing_tunables())

    async def record_account_probe_result(
        self,
        *,
        account_id: str,
        http_status: int,
    ) -> None:
        """Feed a dashboard Force Probe into this process's health state."""
        proxy = cast(_RateLimitServiceProtocol, self)
        await proxy._load_balancer.record_probe_result(
            account_id=account_id,
            http_status=http_status,
        )

    async def rate_limit_headers(
        self,
        *,
        model: str,
        service_tier: str | None,
        account_ids: frozenset[str] | None,
    ) -> dict[str, str]:
        # Standard subscription windows do not govern the additional-quota
        # route. Do not represent them as that model's limits.
        if _gated_limit_name_for_model(model) is not None:
            return {}
        return await get_rate_limit_headers_cache().get(
            lambda: self._compute_rate_limit_headers(model=model, service_tier=service_tier, account_ids=account_ids),
            key=(model, service_tier, account_ids),
        )

    async def _compute_rate_limit_headers(
        self,
        *,
        model: str | None = None,
        service_tier: str | None = None,
        account_ids: frozenset[str] | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        proxy = cast(_RateLimitServiceProtocol, self)
        async with proxy._repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            selected_accounts = _select_accounts_for_limits(accounts)
            if account_ids is not None:
                selected_accounts = [account for account in selected_accounts if account.id in account_ids]
            registry = get_model_registry()
            if model is not None and _mapped_model_has_registry_entry(model, registry=registry):
                selected_accounts = _filter_accounts_for_model(
                    selected_accounts, model, registry=registry, service_tier=service_tier
                )
            if not selected_accounts:
                return headers

            account_map = {account.id: account for account in selected_accounts}
            primary_rows_raw = await self._latest_usage_rows(repos, account_map, "primary")
            secondary_rows_raw = await self._latest_usage_rows(repos, account_map, "secondary")
            monthly_rows = await self._latest_usage_rows(repos, account_map, "monthly")
            primary_rows, secondary_rows = usage_core.normalize_weekly_only_rows(
                primary_rows_raw,
                secondary_rows_raw,
            )
            now = time.time()
            rows_by_window = {
                window: usage_core.expire_elapsed_window_rows(rows, now_epoch=int(now))
                for window, rows in (
                    ("primary", primary_rows),
                    ("secondary", secondary_rows),
                    ("monthly", monthly_rows),
                )
            }
            for window, rows in rows_by_window.items():
                headers.update(_summarize_usage_header_window(rows, account_map, window))
            headers.update(_credits_headers(await self._latest_usage_entries(repos, account_map)))

            first_return = _first_pool_usage_reset(rows_by_window, account_map)
            if first_return is None:
                return headers
            window, row = first_return
            if row.window_minutes is None or row.window_minutes <= 0:
                return headers
            credit_store = get_rate_limit_reset_credits_store()
            now_utc = datetime.fromtimestamp(now, UTC)
            credit_candidates = [
                (account.id, candidate.request_id)
                for account in selected_accounts
                if (candidate := automatic_redeem_candidate(account, credit_store.get(account.id), now=now_utc))
                is not None
            ]

        # Settings and the redeem ledger use their own sessions. Release the
        # usage session first so this can also run with a single connection.
        if not await _has_ready_reset_credit(credit_candidates):
            headers.update(
                _rate_limit_headers(
                    window, used_percent=100.0, window_minutes=row.window_minutes, reset_at=row.reset_at
                )
            )
        return headers

    async def get_rate_limit_payload(self) -> RateLimitStatusPayloadData:
        proxy = cast(_RateLimitServiceProtocol, self)
        async with proxy._repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            latest_usage = await repos.usage.latest_by_account(window="primary")
            if repos.session is not None:
                detach_session_objects(repos.session)

        # Do not hold the request session while an owned refresh checks out its
        # background session; pool_size=1 must still make progress.
        await self._refresh_usage(accounts, latest_usage)

        async with proxy._repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            selected_accounts = _select_accounts_for_limits(accounts)
            if not selected_accounts:
                return RateLimitStatusPayloadData(plan_type="guest")
            account_map = {account.id: account for account in selected_accounts}
            primary_rows_raw = await self._latest_usage_rows(repos, account_map, "primary")
            secondary_rows_raw = await self._latest_usage_rows(repos, account_map, "secondary")
            monthly_rows = await self._latest_usage_rows(repos, account_map, "monthly")
            primary_rows, secondary_rows = usage_core.normalize_weekly_only_rows(
                primary_rows_raw,
                secondary_rows_raw,
            )
            now_epoch = int(time.time())
            primary_rows = usage_core.expire_elapsed_window_rows(primary_rows, now_epoch=now_epoch)
            secondary_rows = usage_core.expire_elapsed_window_rows(secondary_rows, now_epoch=now_epoch)
            monthly_rows = usage_core.expire_elapsed_window_rows(monthly_rows, now_epoch=now_epoch)

            primary_summary = _summarize_window(primary_rows, account_map, "primary")
            secondary_summary = _summarize_window(secondary_rows, account_map, "secondary")
            monthly_summary = _summarize_window(monthly_rows, account_map, "monthly")

            primary_window = _window_snapshot(primary_summary, primary_rows, "primary", now_epoch)
            secondary_window = _window_snapshot(secondary_summary, secondary_rows, "secondary", now_epoch)
            monthly_window = _window_snapshot(monthly_summary, monthly_rows, "monthly", now_epoch)
            limit_reached = not _has_available_usage_account(
                primary_rows=primary_rows,
                secondary_rows=secondary_rows,
                monthly_rows=monthly_rows,
                account_map=account_map,
            )

            additional_rate_limits = await self._build_additional_rate_limits(repos, account_map, now_epoch)

            return RateLimitStatusPayloadData(
                plan_type=_plan_type_for_accounts(selected_accounts),
                rate_limit=_rate_limit_details(
                    primary_window,
                    secondary_window,
                    monthly_window,
                    limit_reached=limit_reached,
                ),
                credits=_credits_snapshot(await self._latest_usage_entries(repos, account_map)),
                additional_rate_limits=additional_rate_limits,
            )

    async def _refresh_usage(
        self,
        accounts: list[Account],
        latest_usage: Mapping[str, UsageHistory],
    ) -> None:
        updater = UsageUpdater(
            BackgroundUsageRepository(),
            BackgroundAccountsRepository(),
            BackgroundAdditionalUsageRepository(),
        )
        await updater.refresh_accounts(
            accounts,
            latest_usage,
            own_singleflight_sessions=True,
            join_existing=True,
        )

    async def _latest_usage_rows(
        self,
        repos: ProxyRepositories,
        account_map: dict[str, Account],
        window: str,
    ) -> list[UsageWindowRow]:
        if not account_map:
            return []
        latest = await repos.usage.latest_by_account(window=window)
        return [usage_history_to_window_row(entry) for entry in latest.values() if entry.account_id in account_map]

    async def _latest_usage_entries(
        self,
        repos: ProxyRepositories,
        account_map: dict[str, Account],
    ) -> list[UsageHistory]:
        if not account_map:
            return []
        latest = await repos.usage.latest_by_account()
        entries = [entry for entry in latest.values() if entry.account_id in account_map]
        seen_accounts = {entry.account_id for entry in entries}
        missing_accounts = set(account_map) - seen_accounts
        if not missing_accounts:
            return entries

        monthly_latest = await repos.usage.latest_by_account(window="monthly")
        entries.extend(entry for entry in monthly_latest.values() if entry.account_id in missing_accounts)
        return entries

    async def _build_additional_rate_limits(
        self,
        repos: ProxyRepositories,
        account_map: dict[str, Account],
        now_epoch: int,
    ) -> list[AdditionalRateLimitData]:
        """Build additional rate limit entries from AdditionalUsageRepository."""
        if not account_map:
            return []

        candidate_account_ids = list(account_map.keys())
        limit_names = await repos.additional_usage.list_limit_names(account_ids=candidate_account_ids)
        additional_limits = []

        for limit_name in limit_names:
            latest_entries = await repos.additional_usage.latest_by_account(
                limit_name=limit_name,
                window="primary",
                account_ids=candidate_account_ids,
            )
            latest_secondary = await repos.additional_usage.latest_by_account(
                limit_name=limit_name,
                window="secondary",
                account_ids=candidate_account_ids,
            )

            filtered_entries = {
                account_id: entry for account_id, entry in latest_entries.items() if account_id in account_map
            }
            filtered_secondary = {
                account_id: entry for account_id, entry in latest_secondary.items() if account_id in account_map
            }

            if not filtered_entries and not filtered_secondary:
                continue

            first_entry = (
                next(iter(filtered_entries.values())) if filtered_entries else next(iter(filtered_secondary.values()))
            )
            metered_feature = first_entry.metered_feature

            window_snapshot = None
            avg_used_percent = None
            if filtered_entries:
                used_percents = [
                    entry.used_percent for entry in filtered_entries.values() if entry.used_percent is not None
                ]
                if used_percents:
                    avg_used_percent = sum(used_percents) / len(used_percents)
                    window_minutes_values = [e.window_minutes for e in filtered_entries.values() if e.window_minutes]
                    reset_at_values = [e.reset_at for e in filtered_entries.values() if e.reset_at is not None]

                    if window_minutes_values and reset_at_values:
                        window_minutes = max(window_minutes_values)
                        limit_window_seconds = int(window_minutes * 60)
                        reset_at = int(min(reset_at_values))
                        reset_after_seconds = max(0, reset_at - now_epoch)

                        window_snapshot = RateLimitWindowSnapshotData(
                            used_percent=int(max(0.0, min(100.0, avg_used_percent))),
                            limit_window_seconds=limit_window_seconds,
                            reset_after_seconds=reset_after_seconds,
                            reset_at=reset_at,
                        )
                    else:
                        # Timing metadata absent - still emit used_percent
                        # so clients retain visibility into quota consumption.
                        window_snapshot = RateLimitWindowSnapshotData(
                            used_percent=int(max(0.0, min(100.0, avg_used_percent))),
                        )

            secondary_window_snapshot = None
            if filtered_secondary:
                sec_used_percents = [e.used_percent for e in filtered_secondary.values() if e.used_percent is not None]
                if sec_used_percents:
                    sec_avg = sum(sec_used_percents) / len(sec_used_percents)
                    sec_window_values = [e.window_minutes for e in filtered_secondary.values() if e.window_minutes]
                    sec_reset_values = [e.reset_at for e in filtered_secondary.values() if e.reset_at is not None]

                    if sec_window_values and sec_reset_values:
                        sec_window_minutes = max(sec_window_values)
                        sec_limit_window_seconds = int(sec_window_minutes * 60)
                        sec_reset_at = int(min(sec_reset_values))
                        sec_reset_after_seconds = max(0, sec_reset_at - now_epoch)
                        secondary_window_snapshot = RateLimitWindowSnapshotData(
                            used_percent=int(max(0.0, min(100.0, sec_avg))),
                            limit_window_seconds=sec_limit_window_seconds,
                            reset_after_seconds=sec_reset_after_seconds,
                            reset_at=sec_reset_at,
                        )
                    else:
                        secondary_window_snapshot = RateLimitWindowSnapshotData(
                            used_percent=int(max(0.0, min(100.0, sec_avg))),
                        )

            rate_limit_details = None
            if avg_used_percent is not None or secondary_window_snapshot is not None:
                # Per-account availability: an account is available when
                # neither its primary nor secondary window is exhausted.
                # Pool is allowed when at least one account can serve.
                all_account_ids = set(filtered_entries.keys()) | set(filtered_secondary.keys())
                any_available = False
                for aid in all_account_ids:
                    pri_pct = filtered_entries[aid].used_percent if aid in filtered_entries else 0.0
                    sec_pct = filtered_secondary[aid].used_percent if aid in filtered_secondary else 0.0
                    if pri_pct < 100.0 and sec_pct < 100.0:
                        any_available = True
                        break
                rate_limit_details = RateLimitStatusDetailsData(
                    allowed=any_available,
                    limit_reached=not any_available,
                    primary_window=window_snapshot,
                    secondary_window=secondary_window_snapshot,
                )

            additional_limits.append(
                AdditionalRateLimitData(
                    quota_key=limit_name,
                    limit_name=first_entry.limit_name,
                    display_label=get_additional_display_label_for_quota_key(limit_name) or first_entry.limit_name,
                    metered_feature=metered_feature,
                    rate_limit=rate_limit_details,
                )
            )

        return additional_limits
