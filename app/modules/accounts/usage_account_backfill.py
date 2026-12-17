"""Usage-account backfill for rollup rows folded before the dimension existed.

The ``usage_account`` dimension (``usage_time_rollup.usage_account_identity``)
was added to the permanent hourly and daily usage rollups after years of
history were already folded. Those rows hold the pending value ``''``. This
runtime pass attributes them in paced slices on its own
watermark (``account_usage_rollup_state.usage_account_backfilled_through``,
hour-aligned, trailing the hourly watermark), under the same state-row lock
as every fold, so it never blocks startup and never interleaves with a fold
slice or a lifecycle mirror.

Per pending row, in order:

1. A Codex row (``account_id`` set) is its account.
2. A NULL-account hourly row inside the raw window is re-derived from raw:
   the raw rows of that exact (hour, dimensions) group, less what resolved
   rows of the group already count, are split by identity. The split is
   used only when its measures equal the rollup row's measures exactly
   (cost to a tight tolerance, with the rounding remainder kept on the
   largest part), which proves the raw rows are the rows the fold counted.
3. A NULL-account, non-deleted row of an hour wholly before the raw window
   is attributed through ``claude_sidecar_usage_events`` (CLIProxyAPI's own
   per-request log) when, for one model on one UTC day - or, failing that,
   one UTC hour - a single sign-in served every event, and the event count
   equals both the candidate rows' request count and all non-deleted
   NULL-account traffic of that bucket and model in the rollups, pending or
   resolved. So an event is never matched while another row could be the
   request it records (OpenRouter, other sign-ins, rows resolved another
   way). Buckets that reach into the raw window are never used, because
   part of their traffic is resolved from raw.
4. Anything else stays whole under ``unattributed``.

Daily rows are then split the way their (already attributed) hourly source
rows are, less what resolved daily rows of the group already count, when
that remainder sums exactly to the daily row; a daily
row whose hours are gone (hourly retention) uses rules 1, 3 (day grain) and 4.

Every step moves whole measures between identities of the same group and
never drops a row, so totals across identities are unchanged. Rows are
deleted and merge-added, so a group that already has rows under the target
identity (a lifecycle mirror that landed first) merges instead of conflicting.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import astuple, replace
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AccountUsageRollupState,
    ClaudeSidecarUsageEvent,
    RequestLog,
    RequestUsageDailyRollup,
    RequestUsageHourlyRollup,
)
from app.db.session import get_background_session, sqlite_writer_section
from app.modules.accounts.usage_rollup import _STATE_ROW_ID, _FoldStatus, _locked_state
from app.modules.accounts.usage_time_rollup import (
    _DAILY_KEY_COLUMNS,
    _DAILY_MEASURE_COLUMNS,
    _HOURLY_KEY_COLUMNS,
    _HOURLY_MEASURE_COLUMNS,
    DAILY_BUCKET_SECONDS,
    DIMENSION_SENTINEL,
    HOURLY_BUCKET_SECONDS,
    TS_MAX_SLICES_PER_PASS,
    USAGE_ACCOUNT_PENDING,
    USAGE_ACCOUNT_UNATTRIBUTED,
    DailyUsageRollupRow,
    HourlyUsageRollupRow,
    RequestUsageTimeRollupRepository,
    _dimension_expr,
    _hourly_measure_selects,
    _requested_at_epoch_bucket_expr,
    epoch_seconds,
    epoch_to_datetime,
    floor_to_day,
    from_dimension,
    sidecar_usage_account,
    usage_account_expr,
)

logger = logging.getLogger(__name__)

# Days per backfill slice transaction. A raw-window day holds a few tens of
# thousands of request-log rows on the reference deployment, so a slice reads
# a bounded, indexed requested_at range and writes a few thousand rollup rows.
BACKFILL_SLICE_DAYS = 7

# Pending rows per slice transaction (hourly plus daily); a slice always
# takes at least one whole day. The reference deployment holds about 4,000
# pending rows per week, so the cap only binds on far busier stores.
BACKFILL_MAX_PENDING_ROWS = 20_000

# Cost is a float sum; raw and rollup sums of the same rows can differ in the
# last bits. Integer measures must match exactly.
_COST_TOLERANCE = 1e-6

_KEY_WIDTH = len(_HOURLY_KEY_COLUMNS)  # same width for the daily key
_USAGE_ACCOUNT_INDEX = _HOURLY_KEY_COLUMNS.index("usage_account")
_COST_INDEX = _HOURLY_MEASURE_COLUMNS.index("cost_usd")


async def run_usage_account_backfill_pass() -> int:
    """Advance the backfill watermark toward the hourly watermark.

    At most ``TS_MAX_SLICES_PER_PASS`` slices per pass, each committed in its
    own transaction with its watermark advance, so a crash re-runs only the
    uncommitted slice (pending rows are re-read; attributed rows are never
    touched again). Returns the number of committed slices.
    """
    committed = 0
    while committed < TS_MAX_SLICES_PER_PASS:
        async with get_background_session() as session:
            status, wrote = await _backfill_next_slice(session)
        if wrote:
            committed += 1
        if status is _FoldStatus.DONE:
            break
    return committed


async def _backfill_next_slice(session: AsyncSession) -> tuple[_FoldStatus, bool]:
    async with sqlite_writer_section():
        state = await _locked_state(session)
        if state is None:
            return _FoldStatus.DONE, False
        # Everything below the hourly watermark: rows above it are written by
        # the current fold with a resolved identity. Daily rows exist only
        # for whole days below the daily watermark (<= floor_day of the
        # hourly one), so a slice ending mid-day never splits a daily row.
        target = state.hourly_folded_through
        watermark = state.usage_account_backfilled_through
        if watermark >= target:
            return _FoldStatus.DONE, False
        start = await _next_pending_day(session, watermark, target)
        if start is None:
            await _advance_watermark(session, target)
            await session.commit()
            return _FoldStatus.DONE, True
        end = await _slice_end(session, start, target)
        await backfill_usage_accounts(session, start, end)
        await _advance_watermark(session, end)
        await session.commit()
        logger.info("Backfilled usage accounts of usage rollups in [%s, %s)", start.isoformat(), end.isoformat())
        return (_FoldStatus.DONE if end >= target else _FoldStatus.CONTINUE), True


async def _next_pending_day(session: AsyncSession, watermark: datetime, target: datetime) -> datetime | None:
    lo, hi = epoch_seconds(watermark), epoch_seconds(target)
    hourly = (
        await session.execute(
            select(func.min(RequestUsageHourlyRollup.bucket_epoch)).where(
                RequestUsageHourlyRollup.usage_account == USAGE_ACCOUNT_PENDING,
                RequestUsageHourlyRollup.bucket_epoch >= lo,
                RequestUsageHourlyRollup.bucket_epoch < hi,
            )
        )
    ).scalar_one_or_none()
    daily = (
        await session.execute(
            select(func.min(RequestUsageDailyRollup.day_epoch)).where(
                RequestUsageDailyRollup.usage_account == USAGE_ACCOUNT_PENDING,
                RequestUsageDailyRollup.day_epoch >= lo,
                RequestUsageDailyRollup.day_epoch < hi,
            )
        )
    ).scalar_one_or_none()
    candidates = [value for value in (hourly, daily) if value is not None]
    if not candidates:
        return None
    return max(watermark, floor_to_day(epoch_to_datetime(min(candidates))))


async def _slice_end(session: AsyncSession, start: datetime, target: datetime) -> datetime:
    """End of the slice that starts at ``start``: whole days, at most
    ``BACKFILL_SLICE_DAYS`` of them and at most ``BACKFILL_MAX_PENDING_ROWS``
    pending rows (always at least one day), capped at ``target``. The cap
    bounds what one slice transaction holds in memory: every map the slice
    builds is keyed by its pending rows' groups."""
    lo = epoch_seconds(start)
    hi = epoch_seconds(min(start + timedelta(days=BACKFILL_SLICE_DAYS), target))
    per_day: Counter[int] = Counter()
    for table, column in (
        (RequestUsageHourlyRollup, RequestUsageHourlyRollup.bucket_epoch),
        (RequestUsageDailyRollup, RequestUsageDailyRollup.day_epoch),
    ):
        # At most one row per hour of the slice: cheap to fold into days here.
        stmt = (
            select(column, func.count())
            .where(table.usage_account == USAGE_ACCOUNT_PENDING, column >= lo, column < hi)
            .group_by(column)
        )
        for bucket, count in (await session.execute(stmt)).all():
            per_day[int(bucket) // DAILY_BUCKET_SECONDS] += int(count)
    total = 0
    end = lo // DAILY_BUCKET_SECONDS * DAILY_BUCKET_SECONDS
    while end < hi:
        count = per_day.get(end // DAILY_BUCKET_SECONDS, 0)
        if total and total + count > BACKFILL_MAX_PENDING_ROWS:
            break
        total += count
        end += DAILY_BUCKET_SECONDS
    return min(epoch_to_datetime(end), target)


async def _advance_watermark(session: AsyncSession, value: datetime) -> None:
    await session.execute(
        update(AccountUsageRollupState)
        .where(AccountUsageRollupState.id == _STATE_ROW_ID)
        .values(usage_account_backfilled_through=value)
    )


async def backfill_usage_accounts(session: AsyncSession, start: datetime, end: datetime) -> None:
    """Attribute every pending hourly and daily row in ``[start, end)``
    (hour-aligned bounds). The caller holds the fold-state lock and commits."""
    lo, hi = epoch_seconds(start), epoch_seconds(end)
    raw_from = await _raw_hours_from(session)
    events = await _EventIndex.load(session, start, end, before=raw_from)
    # Hourly rows first: the daily split reads the attributed hourly rows.
    await _backfill_hourly(session, lo, hi, events, raw_from)
    await _backfill_daily(session, lo, hi, events)


# --- hourly ------------------------------------------------------------------


async def _backfill_hourly(session: AsyncSession, lo: int, hi: int, events: _EventIndex, raw_from: int | None) -> None:
    table = RequestUsageHourlyRollup
    columns = _HOURLY_KEY_COLUMNS + _HOURLY_MEASURE_COLUMNS
    pending_filter = and_(
        table.usage_account == USAGE_ACCOUNT_PENDING, table.bucket_epoch >= lo, table.bucket_epoch < hi
    )
    rows = [
        HourlyUsageRollupRow(*row)
        for row in (await session.execute(select(*(getattr(table, c) for c in columns)).where(pending_filter))).all()
    ]
    if not rows:
        return
    null_rows = [row for row in rows if row.account_id == DIMENSION_SENTINEL]
    raw_rows = [row for row in null_rows if raw_from is not None and row.bucket_epoch >= raw_from]
    raw_split = await _raw_identity_split(session, raw_rows) if raw_rows else {}
    if raw_split:
        # Raw rows a resolved row of the same group already counts are not
        # part of the pending row.
        raw_split = _without_resolved(
            raw_split, await _resolved_parts(session, table, table.bucket_epoch, lo, hi, raw_split.keys())
        )
    # Rows the raw split cannot reproduce exactly fall back to the usage
    # events, which attribute only hours wholly before the raw window.
    unsplit = [
        row for row in null_rows if not _measures_match(_measures(row), _sum_parts(raw_split.get(_group_key(row))))
    ]
    totals = await _sidecar_traffic(session, table, table.bucket_epoch, lo, hi)
    attributed = events.attribute(unsplit, totals, bucket_seconds=HOURLY_BUCKET_SECONDS)

    out: list[HourlyUsageRollupRow] = []
    for row in rows:
        if row.account_id != DIMENSION_SENTINEL:
            out.append(replace(row, usage_account=from_dimension(row.account_id) or USAGE_ACCOUNT_UNATTRIBUTED))
            continue
        key = _group_key(row)
        parts = raw_split.get(key)
        if parts and _measures_match(_measures(row), _sum_parts(parts)):
            out.extend(_split_row(row, parts))
            continue
        out.append(replace(row, usage_account=attributed.get(key, USAGE_ACCOUNT_UNATTRIBUTED)))
    await session.execute(delete(table).where(pending_filter))
    await RequestUsageTimeRollupRepository(session).add_hourly(out)


async def _raw_hours_from(session: AsyncSession) -> int | None:
    """First hour that holds retained request logs. Retention prunes
    oldest-first with a contiguous frontier, so every later hour is intact;
    the first one may be partly pruned, which the exact-measure check of the
    split detects."""
    earliest = (await session.execute(select(func.min(RequestLog.requested_at)))).scalar_one_or_none()
    if earliest is None:
        return None
    return epoch_seconds(earliest) // HOURLY_BUCKET_SECONDS * HOURLY_BUCKET_SECONDS


async def _raw_identity_split(
    session: AsyncSession, rows: Sequence[HourlyUsageRollupRow]
) -> dict[tuple, dict[str, list]]:
    """Raw NULL-account rows of the given rollup rows' hours, aggregated per
    (hour, dimensions, identity) with the fold's own measure expressions."""
    hours = sorted({row.bucket_epoch for row in rows})
    bucket = _requested_at_epoch_bucket_expr(session, HOURLY_BUCKET_SECONDS).label("bucket_epoch")
    api_key_id = _dimension_expr(RequestLog.api_key_id).label("api_key_id")
    service_tier = _dimension_expr(RequestLog.service_tier).label("service_tier")
    is_deleted = RequestLog.deleted_at.is_not(None).label("is_deleted")
    identity = usage_account_expr().label("usage_account")
    wanted = {_group_key(row) for row in rows}
    split: dict[tuple, dict[str, list]] = defaultdict(dict)
    # Contiguous hour runs keep each statement an indexed requested_at range.
    for run_start, run_end in _hour_runs(hours):
        stmt = (
            select(
                bucket,
                api_key_id,
                RequestLog.model,
                service_tier,
                RequestLog.request_kind,
                is_deleted,
                identity,
                *_hourly_measure_selects(session),
            )
            .where(
                RequestLog.account_id.is_(None),
                RequestLog.requested_at >= epoch_to_datetime(run_start),
                RequestLog.requested_at < epoch_to_datetime(run_end),
            )
            .group_by(bucket, api_key_id, RequestLog.model, service_tier, RequestLog.request_kind, is_deleted, identity)
        )
        for result in (await session.execute(stmt)).all():
            key = (int(result[0]), DIMENSION_SENTINEL, *result[1:5], bool(result[5]))
            if key in wanted:
                split[key][result[6]] = list(result[7:])
    return split


def _hour_runs(hours: Sequence[int]) -> Iterable[tuple[int, int]]:
    """Contiguous ``[start, end)`` runs of the sorted hour epochs."""
    run: tuple[int, int] | None = None
    for hour in hours:
        if run is not None and hour == run[1]:
            run = (run[0], hour + HOURLY_BUCKET_SECONDS)
            continue
        if run is not None:
            yield run
        run = (hour, hour + HOURLY_BUCKET_SECONDS)
    if run is not None:
        yield run


# --- daily -------------------------------------------------------------------


async def _backfill_daily(session: AsyncSession, lo: int, hi: int, events: _EventIndex) -> None:
    table = RequestUsageDailyRollup
    columns = _DAILY_KEY_COLUMNS + _DAILY_MEASURE_COLUMNS
    pending_filter = and_(table.usage_account == USAGE_ACCOUNT_PENDING, table.day_epoch >= lo, table.day_epoch < hi)
    rows = [
        DailyUsageRollupRow(*row)
        for row in (await session.execute(select(*(getattr(table, c) for c in columns)).where(pending_filter))).all()
    ]
    if not rows:
        return
    # The pending daily row holds only the hourly contributions that no
    # resolved daily row of the same group already counts (an upgrade that
    # lands mid-day leaves both).
    hourly_split = await _hourly_identity_split(session, lo, hi, {_group_key(row) for row in rows})
    hourly_split = _without_resolved(
        hourly_split, await _resolved_parts(session, table, table.day_epoch, lo, hi, hourly_split.keys())
    )
    unmatched = [
        row for row in rows if not _measures_match(_measures(row), _sum_parts(hourly_split.get(_group_key(row))))
    ]
    totals = await _sidecar_traffic(session, table, table.day_epoch, lo, hi)
    attributed = events.attribute(
        [row for row in unmatched if row.account_id == DIMENSION_SENTINEL], totals, bucket_seconds=DAILY_BUCKET_SECONDS
    )
    out: list[DailyUsageRollupRow] = []
    for row in rows:
        key = _group_key(row)
        parts = hourly_split.get(key)
        if parts and _measures_match(_measures(row), _sum_parts(parts)):
            out.extend(_split_row(row, parts))
        elif row.account_id != DIMENSION_SENTINEL:
            out.append(replace(row, usage_account=from_dimension(row.account_id) or USAGE_ACCOUNT_UNATTRIBUTED))
        else:
            out.append(replace(row, usage_account=attributed.get(key, USAGE_ACCOUNT_UNATTRIBUTED)))
    await session.execute(delete(table).where(pending_filter))
    await RequestUsageTimeRollupRepository(session).add_daily(out)


async def _hourly_identity_split(
    session: AsyncSession, lo: int, hi: int, wanted: Collection[tuple]
) -> dict[tuple, dict[str, list]]:
    """Hourly rows of the days ``[lo, hi)`` summed per (day, dimensions,
    identity) - the attributed source of each daily row - for the ``wanted``
    daily groups only. Rows are streamed, so memory holds no more than those
    groups."""
    hourly = RequestUsageHourlyRollup
    stmt = (
        select(*(getattr(hourly, c) for c in _HOURLY_KEY_COLUMNS + _HOURLY_MEASURE_COLUMNS))
        .where(hourly.bucket_epoch >= lo, hourly.bucket_epoch < hi)
        .execution_options(yield_per=10_000)
    )
    split: dict[tuple, dict[str, list]] = defaultdict(dict)
    async for row in await session.stream(stmt):
        values = list(row)
        day = values[0] // DAILY_BUCKET_SECONDS * DAILY_BUCKET_SECONDS
        key = (day, *values[1:_USAGE_ACCOUNT_INDEX])
        if key not in wanted:
            continue
        identity = values[_USAGE_ACCOUNT_INDEX]
        measures = values[_KEY_WIDTH:]
        existing = split[key].get(identity)
        if existing is None:
            split[key][identity] = measures
        else:
            for index, value in enumerate(measures):
                existing[index] += value
    return split


# --- shared ------------------------------------------------------------------


async def _resolved_parts(
    session: AsyncSession, table, bucket_column, lo: int, hi: int, wanted: Collection[tuple]
) -> dict[tuple, dict[str, list]]:
    """Measures of the already-resolved rows of ``[lo, hi)`` per identity,
    for the ``wanted`` groups only (unique by the primary key). Rows are
    streamed, so memory holds no more than the groups already in hand."""
    columns = (_HOURLY_KEY_COLUMNS if table is RequestUsageHourlyRollup else _DAILY_KEY_COLUMNS) + (
        _HOURLY_MEASURE_COLUMNS
    )
    stmt = (
        select(*(getattr(table, c) for c in columns))
        .where(table.usage_account != USAGE_ACCOUNT_PENDING, bucket_column >= lo, bucket_column < hi)
        .execution_options(yield_per=10_000)
    )
    resolved: dict[tuple, dict[str, list]] = defaultdict(dict)
    async for row in await session.stream(stmt):
        values = list(row)
        key = tuple(values[:_USAGE_ACCOUNT_INDEX])
        if key in wanted:
            resolved[key][values[_USAGE_ACCOUNT_INDEX]] = values[_KEY_WIDTH:]
    return resolved


def _without_resolved(
    split: dict[tuple, dict[str, list]], resolved: dict[tuple, dict[str, list]]
) -> dict[tuple, dict[str, list]]:
    """The source contributions left for each group's pending row: the split
    minus what the group's resolved rows already hold. A group whose resolved
    rows hold anything the source does not explain is dropped, so its pending
    row is never split on that evidence."""
    out: dict[tuple, dict[str, list]] = {}
    for key, parts in split.items():
        held = resolved.get(key)
        if not held:
            out[key] = parts
            continue
        if not held.keys() <= parts.keys():
            continue
        remaining: dict[str, list] = {}
        consistent = True
        for identity, measures in parts.items():
            values = list(measures)
            for index, value in enumerate(held.get(identity, ())):
                values[index] -= value
            if any(_negative(index, value) for index, value in enumerate(values)):
                consistent = False
                break
            if not all(_zero(index, value) for index, value in enumerate(values)):
                remaining[identity] = values
        if consistent and remaining:
            out[key] = remaining
    return out


def _negative(index: int, value) -> bool:
    return value < -_COST_TOLERANCE * max(1.0, abs(value)) if index == _COST_INDEX else value < 0


def _zero(index: int, value) -> bool:
    return abs(value) <= _COST_TOLERANCE if index == _COST_INDEX else value == 0


def _group_key(row) -> tuple:
    """The row's key without the usage-account dimension."""
    return tuple(astuple(row)[:_USAGE_ACCOUNT_INDEX])


def _measures(row) -> list:
    return list(astuple(row)[_KEY_WIDTH:])


def _sum_parts(parts: dict[str, list] | None) -> list | None:
    if not parts:
        return None
    total = [0] * len(_HOURLY_MEASURE_COLUMNS)
    for measures in parts.values():
        for index, value in enumerate(measures):
            total[index] += value
    return total


def _measures_match(expected: list, actual: list | None) -> bool:
    if actual is None:
        return False
    for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
        if index == _COST_INDEX:
            if abs(float(left) - float(right)) > _COST_TOLERANCE * max(1.0, abs(float(left))):
                return False
        elif int(left) != int(right):
            return False
    return True


def _split_row(row, parts: dict[str, list]) -> list:
    """Split ``row`` into one row per identity of ``parts`` when the parts sum
    exactly to the row; otherwise keep it whole under ``unattributed``.
    The cost rounding remainder stays on the largest part, so the split sums
    to the original row's cost."""
    if not _measures_match(_measures(row), _sum_parts(parts)):
        return [replace(row, usage_account=USAGE_ACCOUNT_UNATTRIBUTED)]
    key = list(astuple(row)[:_KEY_WIDTH])
    largest = max(parts, key=lambda identity: (parts[identity][0], parts[identity][_COST_INDEX], identity))
    others_cost = sum(float(parts[identity][_COST_INDEX]) for identity in parts if identity != largest)
    out = []
    for identity, measures in parts.items():
        values = list(measures)
        values[_COST_INDEX] = row.cost_usd - others_cost if identity == largest else float(values[_COST_INDEX])
        key[_USAGE_ACCOUNT_INDEX] = identity
        out.append(type(row)(*key, *values))
    return out


_MODEL_SUFFIX = re.compile(r"\[[^\]]*\]$")


def normalize_sidecar_model(model: str | None) -> str:
    """Model name as CLIProxyAPI logs it: the codex-lb routing prefix
    (``cc/``, ``cp-``, ...) and a context-size suffix (``[1m]``) removed."""
    value = _MODEL_SUFFIX.sub("", (model or "").strip().lower())
    if "/" in value:
        value = value.rsplit("/", 1)[1]
    for prefix in ("cp-", "cp_"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    return value


class _EventIndex:
    """CLIProxyAPI usage events of a slice, counted per (bucket, normalized
    model) and sign-in, at hour and day grain.

    Only buckets that end at or before ``before`` (the first retained raw
    hour) are used. Inside the raw window some of a bucket's traffic is
    resolved from raw, so its events would also count toward unrelated
    unresolved rows; and a row attributed there would hold retained requests
    whose own identity differs, which the late cost repair could not find.
    """

    def __init__(
        self, hourly: dict[tuple[int, str], Counter], daily: dict[tuple[int, str], Counter], before: int | None
    ) -> None:
        self._grains = {HOURLY_BUCKET_SECONDS: hourly, DAILY_BUCKET_SECONDS: daily}
        self._before = before

    @classmethod
    async def load(cls, session: AsyncSession, start: datetime, end: datetime, *, before: int | None) -> _EventIndex:
        hourly: dict[tuple[int, str], Counter] = defaultdict(Counter)
        daily: dict[tuple[int, str], Counter] = defaultdict(Counter)
        event = ClaudeSidecarUsageEvent
        stmt = (
            select(event.timestamp, event.model, event.provider, event.auth_index)
            .where(event.timestamp >= start, event.timestamp < end, event.auth_index.is_not(None))
            .execution_options(yield_per=10_000)
        )
        result = await session.stream(stmt)
        async for timestamp, model, provider, auth_index in result:
            if not auth_index:
                continue
            epoch = epoch_seconds(timestamp)
            identity = sidecar_usage_account((provider or "").strip().lower() or None, auth_index)
            normalized = normalize_sidecar_model(model)
            hourly[(epoch // HOURLY_BUCKET_SECONDS * HOURLY_BUCKET_SECONDS, normalized)][identity] += 1
            daily[(epoch // DAILY_BUCKET_SECONDS * DAILY_BUCKET_SECONDS, normalized)][identity] += 1
        return cls(hourly, daily, before)

    def attribute(self, rows: Sequence, totals: dict[int, Counter], *, bucket_seconds: int) -> dict[tuple, str]:
        """Sign-in of each non-deleted NULL-account row where the exact-count
        rule holds at day grain, else at hour grain (hourly rows only).

        The rule: one sign-in served every event of the (bucket, normalized
        model), and that event count equals both the given rows' request
        count and ``totals`` - all non-deleted NULL-account traffic of the
        bucket and model, pending or resolved. So an event is never matched
        to a row while another row of the bucket (already resolved, or left
        out) could be the request it records."""
        candidates = [row for row in rows if not row.is_deleted]
        out: dict[tuple, str] = {}
        grains = (
            [DAILY_BUCKET_SECONDS]
            if bucket_seconds == DAILY_BUCKET_SECONDS
            else [DAILY_BUCKET_SECONDS, HOURLY_BUCKET_SECONDS]
        )
        for grain in grains:
            remaining = [row for row in candidates if _group_key(row) not in out]
            groups: dict[tuple[int, str], list] = defaultdict(list)
            for row in remaining:
                bucket = _bucket(row) // grain * grain
                groups[(bucket, normalize_sidecar_model(row.model))].append(row)
            index = self._grains[grain]
            for group_key, members in groups.items():
                if self._before is not None and group_key[0] + grain > self._before:
                    continue
                served = index.get(group_key)
                if not served or len(served) != 1:
                    continue
                identity, count = next(iter(served.items()))
                if count != sum(row.request_count for row in members):
                    continue
                if count != totals[grain].get(group_key, 0):
                    continue
                for row in members:
                    out[_group_key(row)] = identity
        return out


async def _sidecar_traffic(session: AsyncSession, table, bucket_column, lo: int, hi: int) -> dict[int, Counter]:
    """Requests of every non-deleted NULL-account row of ``[lo, hi)``,
    pending or resolved, per (bucket, normalized model), at day grain and
    (hourly table) hour grain. Soft-deleted NULL-account rows are traffic of
    deleted Codex accounts, which CLIProxyAPI never served."""
    stmt = (
        select(bucket_column, table.model, func.sum(table.request_count))
        .where(
            table.account_id == DIMENSION_SENTINEL,
            table.is_deleted.is_(False),
            bucket_column >= lo,
            bucket_column < hi,
        )
        .group_by(bucket_column, table.model)
    )
    totals: dict[int, Counter] = {DAILY_BUCKET_SECONDS: Counter(), HOURLY_BUCKET_SECONDS: Counter()}
    hourly = table is RequestUsageHourlyRollup
    for bucket, model, requests in (await session.execute(stmt)).all():
        normalized = normalize_sidecar_model(model)
        totals[DAILY_BUCKET_SECONDS][(int(bucket) // DAILY_BUCKET_SECONDS * DAILY_BUCKET_SECONDS, normalized)] += int(
            requests or 0
        )
        if hourly:
            totals[HOURLY_BUCKET_SECONDS][(int(bucket), normalized)] += int(requests or 0)
    return totals


def _bucket(row) -> int:
    return row.bucket_epoch if isinstance(row, HourlyUsageRollupRow) else row.day_epoch
