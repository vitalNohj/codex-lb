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

Memory is bounded independently of the store's size: pending rows are
keyset-paged (``BACKFILL_PAGE_ROWS``), a split keeps at most
``BACKFILL_MAX_GROUP_IDENTITIES`` identities per group, and the event pass
keeps a few integers per (bucket, model) key for at most
``BACKFILL_MAX_EVENT_KEYS`` keys. A group or key past a limit keeps its
fallback attribution (rule 4), never a partial one.

Every step moves whole measures between identities of the same group and
never drops a row, so totals across identities are unchanged. Rows are
deleted and merge-added, so a group that already has rows under the target
identity (a lifecycle mirror that landed first) merges instead of conflicting.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from dataclasses import astuple, dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, literal, select, tuple_, update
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
# pending rows per week, so the cap only binds on far busier stores. It
# bounds the slice's work; memory is bounded by the limits below.
BACKFILL_MAX_PENDING_ROWS = 20_000

# Pending rows read, split and rewritten per page. Each page is keyset-paged
# by the group key and its rewrite deletes the page's rows by primary key,
# so one statement binds at most this many rows' keys (8 values each).
BACKFILL_PAGE_ROWS = 1_000

# Identities one group may hold in a split. A group with more is never split
# (it keeps its fallback attribution), so one high-cardinality group cannot
# grow memory. Real groups hold one identity per CLIProxyAPI sign-in.
BACKFILL_MAX_GROUP_IDENTITIES = 256

# (bucket, normalized model) keys the event pass of one slice and table
# decides. Candidates of keys past the cap stay unattributed.
BACKFILL_MAX_EVENT_KEYS = 100_000

# Rows buffered per fetch of every streamed read.
_STREAM_ROWS = 10_000

# Rows per DELETE of a page rewrite: their keys (8 values each) stay within
# the classic 999 bind-parameter limit of SQLite.
_DELETE_CHUNK_ROWS = 999 // 8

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
    bounds the work of one slice transaction; the page and key limits bound
    its memory."""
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
    (hour-aligned bounds). The caller holds the fold-state lock and commits.

    Hourly rows first: the daily split reads the attributed hourly rows. For
    each table, a keyset-paged pass resolves what each row's own group
    proves (Codex account, exact split) and leaves the event candidates
    pending; the event pass then decides per (bucket, normalized model) and
    resolves the rest."""
    lo, hi = epoch_seconds(start), epoch_seconds(end)
    raw_from = await _raw_hours_from(session)
    await _backfill_hourly(session, lo, hi, raw_from)
    await _attribute_through_events(session, _HOURLY, lo, hi, raw_from)
    await _backfill_daily(session, lo, hi, raw_from)
    await _attribute_through_events(session, _DAILY, lo, hi, raw_from)


@dataclass(frozen=True)
class _Table:
    model: type
    bucket_column: str
    key_columns: tuple[str, ...]
    row_type: type
    # Event grains, coarsest first. The finest one decides when a row is old
    # enough for event attribution.
    grains: tuple[int, ...]

    @property
    def bucket(self):
        return getattr(self.model, self.bucket_column)

    async def add(self, session: AsyncSession, rows: Sequence) -> None:
        repository = RequestUsageTimeRollupRepository(session)
        if self.model is RequestUsageHourlyRollup:
            await repository.add_hourly(rows)
        else:
            await repository.add_daily(rows)


_HOURLY = _Table(
    RequestUsageHourlyRollup,
    "bucket_epoch",
    _HOURLY_KEY_COLUMNS,
    HourlyUsageRollupRow,
    (DAILY_BUCKET_SECONDS, HOURLY_BUCKET_SECONDS),
)
_DAILY = _Table(RequestUsageDailyRollup, "day_epoch", _DAILY_KEY_COLUMNS, DailyUsageRollupRow, (DAILY_BUCKET_SECONDS,))


async def _pending_pages(session: AsyncSession, spec: _Table, lo: int, hi: int) -> AsyncIterator[list]:
    """The pending rows of ``[lo, hi)`` in pages of ``BACKFILL_PAGE_ROWS``,
    in key order. Each page starts after the last group of the previous
    one, so rows a page leaves pending are not read again, and the caller
    can rewrite a page's groups before it asks for the next page."""
    table = spec.model
    group_columns = [getattr(table, column) for column in spec.key_columns[:_USAGE_ACCOUNT_INDEX]]
    columns = [getattr(table, column) for column in spec.key_columns + _HOURLY_MEASURE_COLUMNS]
    after: tuple | None = None
    while True:
        stmt = select(*columns).where(table.usage_account == USAGE_ACCOUNT_PENDING, spec.bucket >= lo, spec.bucket < hi)
        if after is not None:
            bound = tuple_(*(literal(value, column.type) for column, value in zip(group_columns, after, strict=True)))
            stmt = stmt.where(tuple_(*group_columns) > bound)
        stmt = stmt.order_by(*group_columns).limit(BACKFILL_PAGE_ROWS)
        rows = [spec.row_type(*row) for row in (await session.execute(stmt)).all()]
        if not rows:
            return
        yield rows
        if len(rows) < BACKFILL_PAGE_ROWS:
            return
        after = _group_key(rows[-1])


async def _replace(session: AsyncSession, spec: _Table, handled: Sequence, out: Sequence) -> None:
    """Delete the ``handled`` pending rows and merge-add their replacements."""
    if not handled:
        return
    key = tuple_(*(getattr(spec.model, column) for column in spec.key_columns))
    keys = [astuple(row)[:_KEY_WIDTH] for row in handled]
    for start in range(0, len(keys), _DELETE_CHUNK_ROWS):
        await session.execute(delete(spec.model).where(key.in_(keys[start : start + _DELETE_CHUNK_ROWS])))
    await spec.add(session, out)


def _group_range(table, key_columns: Sequence[str], first: tuple, last: tuple):
    """``first <= group key <= last`` as one row-value range on the leading
    primary-key columns, so the database seeks the range in its key index."""
    columns = [getattr(table, column) for column in key_columns[:_USAGE_ACCOUNT_INDEX]]
    key = tuple_(*columns)

    def bound(values: tuple):
        return tuple_(*(literal(value, column.type) for column, value in zip(columns, values, strict=True)))

    return and_(key >= bound(first), key <= bound(last))


def _fallback(row):
    """A row no split or event resolves: a Codex row is its account; any
    other row stays whole under ``unattributed``."""
    if row.account_id != DIMENSION_SENTINEL:
        return replace(row, usage_account=from_dimension(row.account_id) or USAGE_ACCOUNT_UNATTRIBUTED)
    return replace(row, usage_account=USAGE_ACCOUNT_UNATTRIBUTED)


def _event_candidate(spec: _Table, row, raw_from: int | None) -> bool:
    """Whether the event pass may attribute this row: a non-deleted
    NULL-account row whose finest event bucket ends before the raw window."""
    if row.account_id != DIMENSION_SENTINEL or row.is_deleted:
        return False
    return raw_from is None or _bucket(row) + spec.grains[-1] <= raw_from


class _Split:
    """Measures per identity for the groups of one page. A group that would
    hold more than ``BACKFILL_MAX_GROUP_IDENTITIES`` identities is dropped
    and recorded as crowded, so memory stays bounded and the group is never
    split on that evidence."""

    def __init__(self) -> None:
        self.parts: dict[tuple, dict[str, list]] = {}
        self.crowded: set[tuple] = set()

    def add(self, key: tuple, identity: str, measures: Sequence) -> None:
        if key in self.crowded:
            return
        group = self.parts.setdefault(key, {})
        existing = group.get(identity)
        if existing is not None:
            for index, value in enumerate(measures):
                existing[index] += value
            return
        if len(group) >= BACKFILL_MAX_GROUP_IDENTITIES:
            del self.parts[key]
            self.crowded.add(key)
            return
        group[identity] = list(measures)


# --- hourly ------------------------------------------------------------------


async def _backfill_hourly(session: AsyncSession, lo: int, hi: int, raw_from: int | None) -> None:
    async for rows in _pending_pages(session, _HOURLY, lo, hi):
        raw_rows = [
            row
            for row in rows
            if row.account_id == DIMENSION_SENTINEL and raw_from is not None and row.bucket_epoch >= raw_from
        ]
        split = await _raw_identity_split(session, raw_rows) if raw_rows else {}
        if split:
            # Raw rows a resolved row of the same group already counts are
            # not part of the pending row.
            split = _without_resolved(split, await _resolved_parts(session, _HOURLY, rows, split.keys()))
        handled: list = []
        out: list = []
        for row in rows:
            parts = split.get(_group_key(row))
            if row.account_id == DIMENSION_SENTINEL and parts and _measures_match(_measures(row), _sum_parts(parts)):
                out.extend(_split_row(row, parts))
            elif _event_candidate(_HOURLY, row, raw_from):
                continue
            else:
                out.append(_fallback(row))
            handled.append(row)
        await _replace(session, _HOURLY, handled, out)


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
    (hour, dimensions, identity) with the fold's own measure expressions,
    for those rows' groups only."""
    hours = sorted({row.bucket_epoch for row in rows})
    bucket = _requested_at_epoch_bucket_expr(session, HOURLY_BUCKET_SECONDS).label("bucket_epoch")
    api_key_id = _dimension_expr(RequestLog.api_key_id).label("api_key_id")
    service_tier = _dimension_expr(RequestLog.service_tier).label("service_tier")
    is_deleted = RequestLog.deleted_at.is_not(None).label("is_deleted")
    identity = usage_account_expr().label("usage_account")
    wanted = {_group_key(row) for row in rows}
    split = _Split()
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
            .execution_options(yield_per=_STREAM_ROWS)
        )
        async for result in await session.stream(stmt):
            key = (int(result[0]), DIMENSION_SENTINEL, *result[1:5], bool(result[5]))
            if key in wanted:
                split.add(key, result[6], result[7:])
    return split.parts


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


async def _backfill_daily(session: AsyncSession, lo: int, hi: int, raw_from: int | None) -> None:
    async for rows in _pending_pages(session, _DAILY, lo, hi):
        # The pending daily row holds only the hourly contributions that no
        # resolved daily row of the same group already counts (an upgrade
        # that lands mid-day leaves both).
        split = await _hourly_identity_split(session, rows)
        if split:
            split = _without_resolved(split, await _resolved_parts(session, _DAILY, rows, split.keys()))
        handled: list = []
        out: list = []
        for row in rows:
            parts = split.get(_group_key(row))
            if parts and _measures_match(_measures(row), _sum_parts(parts)):
                out.extend(_split_row(row, parts))
            elif _event_candidate(_DAILY, row, raw_from):
                continue
            else:
                out.append(_fallback(row))
            handled.append(row)
        await _replace(session, _DAILY, handled, out)


async def _hourly_identity_split(
    session: AsyncSession, page: Sequence[DailyUsageRollupRow]
) -> dict[tuple, dict[str, list]]:
    """Hourly rows summed per (day, dimensions, identity) - the attributed
    source of each daily row - for the groups of one pending daily ``page``.

    The page is a contiguous range of daily group keys, so on each of its
    days its groups' dimensions lie between the day's first and last page
    row. For every hour of such a day, that is one primary-key range of the
    hourly table: each read seeks only the page's groups, never the rest of
    the day's hourly rows."""
    hourly = RequestUsageHourlyRollup
    wanted = {_group_key(row) for row in page}
    first_last: dict[int, tuple[tuple, tuple]] = {}
    for row in page:
        dims = _group_key(row)[1:]
        first, _ = first_last.get(row.day_epoch, (dims, dims))
        first_last[row.day_epoch] = (first, dims)
    columns = [getattr(hourly, c) for c in _HOURLY_KEY_COLUMNS + _HOURLY_MEASURE_COLUMNS]
    split = _Split()
    for day, (first, last) in first_last.items():
        for hour in range(day, day + DAILY_BUCKET_SECONDS, HOURLY_BUCKET_SECONDS):
            stmt = (
                select(*columns)
                .where(_group_range(hourly, _HOURLY_KEY_COLUMNS, (hour, *first), (hour, *last)))
                .execution_options(yield_per=_STREAM_ROWS)
            )
            async for row in await session.stream(stmt):
                values = list(row)
                key = (day, *values[1:_USAGE_ACCOUNT_INDEX])
                if key in wanted:
                    split.add(key, values[_USAGE_ACCOUNT_INDEX], values[_KEY_WIDTH:])
    return split.parts


# --- shared ------------------------------------------------------------------


async def _resolved_parts(session: AsyncSession, spec: _Table, page: Sequence, wanted: Collection[tuple]) -> _Split:
    """Measures of the already-resolved rows per identity, for the ``wanted``
    groups of one pending ``page`` only. The page is a contiguous range of
    group keys, so its resolved siblings are one primary-key range: the read
    seeks that range, not the page's whole buckets."""
    table = spec.model
    stmt = (
        select(*(getattr(table, c) for c in spec.key_columns + _HOURLY_MEASURE_COLUMNS))
        .where(
            _group_range(table, spec.key_columns, _group_key(page[0]), _group_key(page[-1])),
            table.usage_account != USAGE_ACCOUNT_PENDING,
        )
        .execution_options(yield_per=_STREAM_ROWS)
    )
    resolved = _Split()
    async for row in await session.stream(stmt):
        values = list(row)
        key = tuple(values[:_USAGE_ACCOUNT_INDEX])
        if key in wanted:
            resolved.add(key, values[_USAGE_ACCOUNT_INDEX], values[_KEY_WIDTH:])
    return resolved


def _without_resolved(split: dict[tuple, dict[str, list]], resolved: _Split) -> dict[tuple, dict[str, list]]:
    """The source contributions left for each group's pending row: the split
    minus what the group's resolved rows already hold. A group whose resolved
    rows hold anything the source does not explain (or too many identities
    to hold) is dropped, so its pending row is never split on that evidence."""
    out: dict[tuple, dict[str, list]] = {}
    for key, parts in split.items():
        if key in resolved.crowded:
            continue
        held = resolved.parts.get(key)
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


def _bucket(row) -> int:
    return row.bucket_epoch if isinstance(row, HourlyUsageRollupRow) else row.day_epoch


# --- usage events ------------------------------------------------------------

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


# An event key: (grain, bucket epoch at that grain, normalized model).
_EventKey = tuple[int, int, str]


async def _attribute_through_events(
    session: AsyncSession, spec: _Table, lo: int, hi: int, raw_from: int | None
) -> None:
    """Resolve the rows the paged pass left pending (the event candidates)
    through ``claude_sidecar_usage_events``.

    Per (bucket, normalized model) key, coarsest grain first: the key's
    candidates go to a sign-in when that one sign-in served every event of
    the key, and the event count equals both the candidates' request count
    and all non-deleted NULL-account traffic of the key in the rollups,
    pending or resolved. So an event is never matched while another row of
    the key (resolved another way, or of another source) could be the
    request it records. Keys that reach into the raw window are never used:
    part of their traffic is resolved from raw. Every other candidate stays
    whole under ``unattributed``.

    Memory holds a few integers per key, at most ``BACKFILL_MAX_EVENT_KEYS``
    keys; candidates of keys past the cap stay unattributed."""
    candidates = await _candidate_requests(session, spec, lo, hi, raw_from)
    decided: dict[_EventKey, str] = {}
    if candidates:
        totals = await _sidecar_traffic(session, spec, lo, hi, candidates.keys())
        served = await _served_by(session, lo, hi, candidates.keys())
        for key, requests in candidates.items():
            identity, count = served.get(key, (None, 0))
            if identity is not None and count == requests == totals.get(key, 0):
                decided[key] = identity
    async for rows in _pending_pages(session, spec, lo, hi):
        out = []
        for row in rows:
            identity = None
            if _event_candidate(spec, row, raw_from):
                model = normalize_sidecar_model(row.model)
                identity = next(
                    (
                        decided[key]
                        for grain in spec.grains
                        if (key := (grain, _bucket(row) // grain * grain, model)) in decided
                    ),
                    None,
                )
            out.append(replace(row, usage_account=identity) if identity else _fallback(row))
        await _replace(session, spec, rows, out)


def _event_keys(spec: _Table, bucket: int, model: str | None, raw_from: int | None) -> Iterable[_EventKey]:
    """The event keys of a rollup bucket that end before the raw window."""
    normalized = normalize_sidecar_model(model)
    for grain in spec.grains:
        start = bucket // grain * grain
        if raw_from is None or start + grain <= raw_from:
            yield (grain, start, normalized)


async def _candidate_requests(
    session: AsyncSession, spec: _Table, lo: int, hi: int, raw_from: int | None
) -> dict[_EventKey, int]:
    """Requests of the pending event candidates per event key. Every pending
    row left at this point is a candidate. Rows are read in key order and
    only the first ``BACKFILL_MAX_EVENT_KEYS`` keys are kept, so every kept
    key's count is complete."""
    table = spec.model
    stmt = (
        select(spec.bucket, table.model, func.sum(table.request_count))
        .where(table.usage_account == USAGE_ACCOUNT_PENDING, spec.bucket >= lo, spec.bucket < hi)
        .group_by(spec.bucket, table.model)
        .order_by(spec.bucket, table.model)
        .execution_options(yield_per=_STREAM_ROWS)
    )
    requests: dict[_EventKey, int] = {}
    async for bucket, model, count in await session.stream(stmt):
        for key in _event_keys(spec, int(bucket), model, raw_from):
            if key in requests:
                requests[key] += int(count or 0)
            elif len(requests) < BACKFILL_MAX_EVENT_KEYS:
                requests[key] = int(count or 0)
    return requests


async def _sidecar_traffic(
    session: AsyncSession, spec: _Table, lo: int, hi: int, wanted: Collection[_EventKey]
) -> dict[_EventKey, int]:
    """Requests of every non-deleted NULL-account row of ``[lo, hi)``,
    pending or resolved, per wanted event key. Soft-deleted NULL-account
    rows are traffic of deleted Codex accounts, which CLIProxyAPI never
    served."""
    table = spec.model
    stmt = (
        select(spec.bucket, table.model, func.sum(table.request_count))
        .where(
            table.account_id == DIMENSION_SENTINEL,
            table.is_deleted.is_(False),
            spec.bucket >= lo,
            spec.bucket < hi,
        )
        .group_by(spec.bucket, table.model)
        .execution_options(yield_per=_STREAM_ROWS)
    )
    totals: Counter[_EventKey] = Counter()
    async for bucket, model, count in await session.stream(stmt):
        for key in _event_keys(spec, int(bucket), model, None):
            if key in wanted:
                totals[key] += int(count or 0)
    return totals


async def _served_by(
    session: AsyncSession, lo: int, hi: int, wanted: Collection[_EventKey]
) -> dict[_EventKey, tuple[str | None, int]]:
    """Per wanted event key: the one sign-in that served its events and
    their count, or ``None`` when more than one sign-in served the key."""
    event = ClaudeSidecarUsageEvent
    stmt = (
        select(event.timestamp, event.model, event.provider, event.auth_index)
        .where(
            event.timestamp >= epoch_to_datetime(lo),
            event.timestamp < epoch_to_datetime(hi),
            event.auth_index.is_not(None),
        )
        .execution_options(yield_per=_STREAM_ROWS)
    )
    served: dict[_EventKey, tuple[str | None, int]] = {}
    async for timestamp, model, provider, auth_index in await session.stream(stmt):
        if not auth_index:
            continue
        epoch = epoch_seconds(timestamp)
        normalized = normalize_sidecar_model(model)
        identity = sidecar_usage_account((provider or "").strip().lower() or None, auth_index)
        for grain in (DAILY_BUCKET_SECONDS, HOURLY_BUCKET_SECONDS):
            key = (grain, epoch // grain * grain, normalized)
            if key not in wanted:
                continue
            current, count = served.get(key, (identity, 0))
            served[key] = (current if current == identity else None, count + 1)
    return served
