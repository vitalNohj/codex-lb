"""Usage accounts: readable names and lifetime reads per usage account.

A usage account (``usage_time_rollup.usage_account_identity``) is a Codex
account, one CLIProxyAPI sign-in (``sidecar:<provider>:<auth_index>``), a
sidecar source without a known sign-in (``source:<source>``), or
``unattributed``. Reports and the dashboard list each one as its own account.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.time import utcnow
from app.db.models import Account, ClaudeSidecarUsageEvent, DashboardSettings
from app.modules.accounts.schemas import AccountRequestUsage, AccountSummary
from app.modules.accounts.usage_time_rollup import (
    USAGE_ACCOUNT_SIDECAR_PREFIX,
    USAGE_ACCOUNT_SOURCE_PREFIX,
    USAGE_ACCOUNT_UNATTRIBUTED,
    is_codex_usage_account,
    sidecar_usage_account,
)
from app.modules.claude_sidecar.quota import snapshot_from_json
from app.modules.openai_compat.endpoints import parse_openai_compat_endpoints
from app.modules.reports import history

if TYPE_CHECKING:
    from app.modules.accounts.repository import AccountRequestUsageSummary

# Kind of a usage account, for grouping in the UI.
KIND_CODEX = "codex"
KIND_SIDECAR = "sidecar"
KIND_SOURCE = "source"
KIND_UNATTRIBUTED = "unattributed"

_PROVIDER_LABELS = {
    "claude": "Claude",
    "codex": "Codex",
    "openai": "OpenAI",
    "xai": "xAI",
    "unknown": "Sidecar",
}
_SOURCE_LABELS = {
    "claude_sidecar": "CLIProxyAPI (sign-in not recorded)",
    "openrouter_sidecar": "OpenRouter",
    "orcarouter_sidecar": "OrcaRouter",
    "opencode_go_sidecar": "OpenCode Go",
    "omniroute_sidecar": "OmniRoute",
    "ollama_sidecar": "Ollama",
    "limit_warmup": "Limit warmup",
}
_SHORT_INDEX = 8
# Far enough back to cover every rollup row (the history union clamps its
# branches to the rows that exist).
LIFETIME_START = datetime(1970, 1, 2)


@dataclass(frozen=True, slots=True)
class UsageAccountLabel:
    usage_account: str
    kind: str
    name: str
    provider: str | None = None
    account_id: str | None = None


@dataclass(frozen=True, slots=True)
class UsageAccountTotals:
    usage_account: str
    requests: int
    errors: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cost_usd: float


@dataclass(frozen=True, slots=True)
class UsageAccountMonth:
    usage_account: str
    month: str
    requests: int
    errors: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cost_usd: float


def describe_usage_account(
    identity: str,
    *,
    account_names: dict[str, str] | None = None,
    sidecar_names: dict[str, str] | None = None,
    source_names: dict[str, str] | None = None,
) -> UsageAccountLabel:
    """Readable name of one usage account. Unknown names fall back to the
    provider and a short sign-in index, or the raw source."""
    if identity == USAGE_ACCOUNT_UNATTRIBUTED:
        return UsageAccountLabel(identity, KIND_UNATTRIBUTED, "Unattributed")
    if identity.startswith(USAGE_ACCOUNT_SIDECAR_PREFIX):
        provider, _, auth_index = identity[len(USAGE_ACCOUNT_SIDECAR_PREFIX) :].partition(":")
        provider_label = _PROVIDER_LABELS.get(provider, provider)
        name = (sidecar_names or {}).get(identity)
        if name:
            name = f"{name} ({provider_label})"
        else:
            name = f"{provider_label} sign-in {auth_index[:_SHORT_INDEX]}"
        return UsageAccountLabel(identity, KIND_SIDECAR, name, provider=provider)
    if identity.startswith(USAGE_ACCOUNT_SOURCE_PREFIX):
        source = identity[len(USAGE_ACCOUNT_SOURCE_PREFIX) :]
        name = (source_names or {}).get(source) or _SOURCE_LABELS.get(source) or source
        return UsageAccountLabel(identity, KIND_SOURCE, name, provider=source)
    name = (account_names or {}).get(identity) or identity
    return UsageAccountLabel(identity, KIND_CODEX, name, account_id=identity)


async def describe_usage_accounts(session: AsyncSession, identities: Iterable[str]) -> dict[str, UsageAccountLabel]:
    """Labels for the given identities, with the names codex-lb already knows:
    Codex account alias/email, the CLIProxyAPI auth email of each sign-in
    (the live quota snapshot, else the latest usage event), and the
    configured OpenAI-compatible endpoint names."""
    identities = list(dict.fromkeys(identities))
    codex_ids = [identity for identity in identities if is_codex_usage_account(identity)]
    account_names: dict[str, str] = {}
    if codex_ids:
        rows = await session.execute(select(Account.id, Account.alias, Account.email).where(Account.id.in_(codex_ids)))
        account_names = {account_id: alias or email for account_id, alias, email in rows.all()}
    sidecar_ids = [identity for identity in identities if identity.startswith(USAGE_ACCOUNT_SIDECAR_PREFIX)]
    settings = await session.get(DashboardSettings, 1)
    sidecar_names = await _sidecar_names(session, settings, sidecar_ids) if sidecar_ids else {}
    source_names = _source_names(settings)
    return {
        identity: describe_usage_account(
            identity, account_names=account_names, sidecar_names=sidecar_names, source_names=source_names
        )
        for identity in identities
    }


async def _sidecar_names(
    session: AsyncSession, settings: DashboardSettings | None, identities: Collection[str]
) -> dict[str, str]:
    names: dict[str, str] = {}
    wanted = set(identities)
    snapshot = snapshot_from_json(settings.claude_sidecar_quota_state_json) if settings is not None else None
    if snapshot is not None:
        for auth in snapshot.accounts:
            if not auth.auth_index:
                continue
            identity = sidecar_usage_account((auth.provider or "claude").strip().lower(), auth.auth_index)
            label = auth.email or auth.name
            if identity in wanted and label:
                names[identity] = label
    missing = wanted - names.keys()
    if missing:
        # CLIProxyAPI records the auth label (its email) as each usage
        # event's source; the latest one names sign-ins no longer listed.
        event = ClaudeSidecarUsageEvent
        latest = (
            select(event.provider, event.auth_index, func.max(event.id).label("id"))
            .where(event.auth_index.in_([identity.rsplit(":", 1)[1] for identity in missing]))
            .group_by(event.provider, event.auth_index)
            .subquery()
        )
        rows = await session.execute(
            select(latest.c.provider, latest.c.auth_index, event.source).join(event, event.id == latest.c.id)
        )
        for provider, auth_index, source in rows.all():
            identity = sidecar_usage_account((provider or "").strip().lower() or None, auth_index)
            if identity in missing and source and not source.startswith("["):
                names[identity] = source
    return names


def _source_names(settings: DashboardSettings | None) -> dict[str, str]:
    if settings is None:
        return {}
    return {
        endpoint.provider_id: endpoint.name
        for endpoint in parse_openai_compat_endpoints(settings.openai_compat_endpoints_json)
    }


def attach_sidecar_auth_usage(
    summaries: Iterable[AccountSummary], usage: dict[str, AccountRequestUsageSummary]
) -> None:
    """Set each CLIProxyAPI sign-in row's lifetime ``request_usage`` from
    its usage account (sign-ins with no usage keep ``None``)."""
    for summary in summaries:
        for auth in summary.sidecar_auths or ():
            if not auth.auth_index:
                continue
            provider = (auth.provider or summary.provider or "claude").strip().lower()
            row = usage.get(sidecar_usage_account(provider, auth.auth_index))
            if row is None:
                continue
            auth.request_usage = AccountRequestUsage(
                request_count=row.request_count,
                total_tokens=row.total_tokens,
                cached_input_tokens=row.cached_input_tokens,
                total_cost_usd=row.total_cost_usd,
            )


async def lifetime_totals_by_usage_account(
    session: AsyncSession, *, exclude_deleted: bool = True, until: datetime | None = None
) -> dict[str, UsageAccountTotals]:
    """Lifetime totals per usage account from the permanent rollups plus
    the raw tail (soft-deleted rows excluded by default, like the dashboard
    lifetime numbers)."""
    union = history.history_window_union(
        session, LIFETIME_START, until or utcnow(), exclude_deleted=exclude_deleted
    ).subquery()
    stmt = select(union.c.usage_account, *_measure_sums(union)).group_by(union.c.usage_account)
    return {
        row.usage_account: UsageAccountTotals(row.usage_account, *_measure_values(row))
        for row in (await session.execute(stmt)).all()
    }


async def monthly_by_usage_account(
    session: AsyncSession,
    *,
    usage_accounts: Collection[str] | None = None,
    exclude_deleted: bool = False,
    until: datetime | None = None,
) -> list[UsageAccountMonth]:
    """Lifetime per UTC month per usage account, served from the daily
    rollups (hourly and raw only for the days not folded yet). Soft-deleted
    rows are kept by default, like the reports."""
    union = history.history_window_union(
        session, LIFETIME_START, until or utcnow(), month=True, exclude_deleted=exclude_deleted
    ).subquery()
    stmt = select(union.c.usage_account, union.c.month, *_measure_sums(union)).group_by(
        union.c.usage_account, union.c.month
    )
    if usage_accounts:
        stmt = stmt.where(union.c.usage_account.in_(list(usage_accounts)))
    stmt = stmt.order_by(union.c.month.asc(), union.c.usage_account.asc())
    return [
        UsageAccountMonth(row.usage_account, row.month, *_measure_values(row))
        for row in (await session.execute(stmt)).all()
    ]


def _measure_sums(union) -> list:
    return [
        func.coalesce(func.sum(union.c.requests), 0).label("requests"),
        func.coalesce(func.sum(union.c.errors), 0).label("errors"),
        func.coalesce(func.sum(union.c.input_tokens), 0).label("input_tokens"),
        func.coalesce(func.sum(union.c.cached_tokens), 0).label("cached_tokens"),
        func.coalesce(func.sum(union.c.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(union.c.reasoning_tokens), 0).label("reasoning_tokens"),
        func.coalesce(func.sum(union.c.cost_usd), 0.0).label("cost_usd"),
    ]


def _measure_values(row) -> tuple:
    return (
        int(row.requests or 0),
        int(row.errors or 0),
        int(row.input_tokens or 0),
        int(row.cached_tokens or 0),
        int(row.output_tokens or 0),
        int(row.reasoning_tokens or 0),
        float(row.cost_usd or 0.0),
    )
