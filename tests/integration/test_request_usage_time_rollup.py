from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import Delete, delete, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.accounts.usage_time_rollup as time_rollup_module
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    AccountUsageRollupState,
    RequestConversationHourlyRollup,
    RequestLog,
    RequestUsageDailyRollup,
    RequestUsageHourlyRollup,
)
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.usage_rollup import FOLD_LAG, lock_fold_state
from app.modules.accounts.usage_time_rollup import (
    DAILY_BUCKET_SECONDS,
    DIMENSION_SENTINEL,
    HOURLY_BUCKET_SECONDS,
    QUARTER_SLOT_SECONDS,
    TS_FOLD_SLICE,
    TS_MAX_SLICES_PER_PASS,
    DailyUsageRollupRow,
    HourlyErrorRollupRow,
    HourlyUsageRollupRow,
    QuarterDemandRollupRow,
    RequestUsageTimeRollupRepository,
    epoch_seconds,
    epoch_to_datetime,
    floor_to_day,
    floor_to_hour,
    from_dimension,
    mirror_account_soft_delete_into_time_rollups,
    run_conversation_fold_pass,
    run_daily_fold_pass,
    run_hourly_fold_pass,
    to_dimension,
    usage_account_identity,
)
from app.modules.accounts.usage_time_rollup_read import (
    conversation_labeled_day_counts_stmt,
    conversation_labeled_presence_union,
)
from app.modules.reports.repository import ReportsRepository, _daily_bucket_ranges
from app.modules.request_logs.repository import RequestLogsRepository

pytestmark = pytest.mark.integration

_EPOCH = datetime(1970, 1, 1)
_S = DIMENSION_SENTINEL  # stored NULL-dimension sentinel
_HOUR = 1_753_300_800  # 2025-07-23T20:00:00Z, a whole UTC hour


def _hourly_row(
    bucket_epoch: int = _HOUR,
    *,
    account_id: str = "acc_a",
    api_key_id: str = DIMENSION_SENTINEL,
    model: str = "gpt-5.1-codex",
    service_tier: str = DIMENSION_SENTINEL,
    request_kind: str = "normal",
    is_deleted: bool = False,
    usage_account: str | None = None,
    **measures,
) -> HourlyUsageRollupRow:
    return HourlyUsageRollupRow(
        bucket_epoch=bucket_epoch,
        account_id=account_id,
        api_key_id=api_key_id,
        model=model,
        service_tier=service_tier,
        request_kind=request_kind,
        is_deleted=is_deleted,
        usage_account=_default_usage_account(account_id) if usage_account is None else usage_account,
        **measures,
    )


def _default_usage_account(account_id: str) -> str:
    """The identity the fold derives for a row with no sidecar attribution."""
    return usage_account_identity(from_dimension(account_id), None, None, None)


async def _bootstrap_state() -> None:
    async with SessionLocal() as session:
        await lock_fold_state(session)
        await session.commit()


def test_dimension_sentinel_round_trip():
    assert to_dimension(None) == DIMENSION_SENTINEL
    assert to_dimension("acc_a") == "acc_a"
    assert from_dimension(DIMENSION_SENTINEL) is None
    assert from_dimension("acc_a") == "acc_a"
    # The encoding is injective: '' is a legitimate raw value (the request
    # models accept empty-string service_tier/reasoning_effort) distinct
    # from NULL, and sentinel-prefixed raw values are escaped.
    values = (None, "", "flex", DIMENSION_SENTINEL, DIMENSION_SENTINEL + "x", DIMENSION_SENTINEL * 2)
    encoded = [to_dimension(value) for value in values]
    assert len(set(encoded)) == len(values)
    assert [from_dimension(item) for item in encoded] == list(values)
    assert to_dimension("") == ""
    assert from_dimension("") == ""
    assert HOURLY_BUCKET_SECONDS == 3600
    assert QUARTER_SLOT_SECONDS == 900


@pytest.mark.asyncio
async def test_read_without_state_row_returns_no_watermark(db_setup):
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        for rows, watermark in (
            await repo.read_hourly(),
            await repo.read_errors(),
            await repo.read_demand(),
        ):
            assert rows == []
            assert watermark is None


@pytest.mark.asyncio
async def test_bootstrap_state_defaults_hourly_watermark_to_epoch(db_setup):
    # The lifetime bootstrap inserts only (id, folded_through); the hourly
    # watermark must come from the column's server default so pre-existing
    # write paths need no change.
    await _bootstrap_state()
    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        assert state.hourly_folded_through == _EPOCH
        assert state.conversation_folded_through == _EPOCH

        repo = RequestUsageTimeRollupRepository(session)
        rows, watermark = await repo.read_hourly()
        assert rows == []
        assert watermark == _EPOCH


@pytest.mark.asyncio
async def test_hourly_upsert_inserts_then_merge_adds(db_setup):
    await _bootstrap_state()
    row = _hourly_row(
        request_count=3,
        error_count=1,
        input_tokens=1000,
        output_tokens=50,
        reasoning_tokens=20,
        output_or_reasoning_tokens=50,
        cached_input_tokens=800,
        cached_input_tokens_clamped=800,
        cost_usd=0.5,
        cost_count=3,
    )
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly([row])
        await session.commit()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly([row])
        await session.commit()

    async with SessionLocal() as session:
        rows, watermark = await RequestUsageTimeRollupRepository(session).read_hourly()
        assert watermark == _EPOCH
        assert len(rows) == 1
        merged = rows[0]
        assert merged.bucket_epoch == _HOUR
        assert merged.account_id == "acc_a"
        assert merged.api_key_id == DIMENSION_SENTINEL
        assert merged.is_deleted is False
        assert merged.request_count == 6
        assert merged.error_count == 2
        assert merged.input_tokens == 2000
        assert merged.output_tokens == 100
        assert merged.reasoning_tokens == 40
        assert merged.output_or_reasoning_tokens == 100
        assert merged.cached_input_tokens == 1600
        assert merged.cached_input_tokens_clamped == 1600
        assert merged.cost_usd == pytest.approx(1.0)
        assert merged.cost_count == 6


@pytest.mark.asyncio
async def test_hourly_upsert_premerges_duplicate_keys_in_one_batch(db_setup):
    # PostgreSQL rejects one INSERT..ON CONFLICT touching the same key twice;
    # the repository must pre-merge instead of relying on the dialect.
    await _bootstrap_state()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly(
            [
                _hourly_row(request_count=1, input_tokens=10),
                _hourly_row(request_count=2, input_tokens=30),
                _hourly_row(request_kind="warmup", request_count=5),
            ]
        )
        await session.commit()

    async with SessionLocal() as session:
        rows, _ = await RequestUsageTimeRollupRepository(session).read_hourly()
        by_kind = {row.request_kind: row for row in rows}
        assert by_kind["normal"].request_count == 3
        assert by_kind["normal"].input_tokens == 40
        assert by_kind["warmup"].request_count == 5


@pytest.mark.asyncio
async def test_dimension_variants_are_distinct_rows(db_setup):
    # is_deleted and the '' sentinels are PK participants: the same hour and
    # model must keep deleted/live and attributed/orphaned traffic separate.
    await _bootstrap_state()
    variants = [
        _hourly_row(request_count=1),
        _hourly_row(request_count=1, is_deleted=True),
        _hourly_row(request_count=1, account_id=DIMENSION_SENTINEL),
        _hourly_row(request_count=1, api_key_id="key_b"),
        _hourly_row(request_count=1, service_tier="flex"),
    ]
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly(variants)
        await session.commit()

    async with SessionLocal() as session:
        rows, _ = await RequestUsageTimeRollupRepository(session).read_hourly()
        assert len(rows) == 5
        assert all(row.request_count == 1 for row in rows)


@pytest.mark.asyncio
async def test_read_range_is_half_open(db_setup):
    await _bootstrap_state()
    hours = [_HOUR, _HOUR + 3600, _HOUR + 7200]
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly([_hourly_row(bucket_epoch=hour, request_count=1) for hour in hours])
        await session.commit()

    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        rows, watermark = await repo.read_hourly(since_epoch=_HOUR, until_epoch=_HOUR + 7200)
        assert sorted(row.bucket_epoch for row in rows) == [_HOUR, _HOUR + 3600]
        assert watermark == _EPOCH

        # An empty range still reports the watermark (LEFT JOIN from state).
        rows, watermark = await repo.read_hourly(since_epoch=_HOUR + 10 * 3600)
        assert rows == []
        assert watermark == _EPOCH


@pytest.mark.asyncio
async def test_error_satellite_upsert_and_range_read(db_setup):
    await _bootstrap_state()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_errors(
            [
                HourlyErrorRollupRow(bucket_epoch=_HOUR, account_id="acc_a", error_code="upstream_500", error_count=2),
                HourlyErrorRollupRow(bucket_epoch=_HOUR, account_id="acc_a", error_code="upstream_500", error_count=3),
                HourlyErrorRollupRow(
                    bucket_epoch=_HOUR + 3600,
                    account_id=DIMENSION_SENTINEL,
                    error_code="timeout",
                    error_count=1,
                ),
            ]
        )
        await session.commit()

    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        rows, watermark = await repo.read_errors()
        assert watermark == _EPOCH
        by_code = {(row.bucket_epoch, row.error_code): row for row in rows}
        assert by_code[(_HOUR, "upstream_500")].error_count == 5
        assert by_code[(_HOUR + 3600, "timeout")].account_id == DIMENSION_SENTINEL

        rows, _ = await repo.read_errors(since_epoch=_HOUR + 3600)
        assert [row.error_code for row in rows] == ["timeout"]


@pytest.mark.asyncio
async def test_quarter_demand_upsert_and_range_read(db_setup):
    await _bootstrap_state()
    slot = _HOUR  # any 900-multiple; whole hours are too
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_demand(
            [
                QuarterDemandRollupRow(
                    slot_epoch=slot,
                    account_id="acc_a",
                    api_key_id="key_1",
                    model="gpt-5.1-codex",
                    reasoning_effort="",
                    request_kind="normal",
                    status="success",
                    is_deleted=False,
                    request_count=2,
                    input_tokens=100,
                    output_or_reasoning_tokens=40,
                    cached_input_tokens=80,
                    cost_usd=0.2,
                ),
                QuarterDemandRollupRow(
                    slot_epoch=slot,
                    account_id="acc_a",
                    api_key_id="key_1",
                    model="gpt-5.1-codex",
                    reasoning_effort="",
                    request_kind="normal",
                    status="success",
                    is_deleted=True,
                    request_count=7,
                ),
                QuarterDemandRollupRow(
                    slot_epoch=slot + QUARTER_SLOT_SECONDS,
                    account_id="acc_a",
                    api_key_id="",
                    model="gpt-5.1-codex",
                    reasoning_effort="medium",
                    request_kind="warmup",
                    status="success",
                    is_deleted=False,
                    request_count=1,
                ),
            ]
        )
        await session.commit()

    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        rows, watermark = await repo.read_demand()
        assert watermark == _EPOCH
        assert len(rows) == 3
        by_key = {(row.slot_epoch, row.request_kind, row.is_deleted): row for row in rows}
        assert by_key[(slot, "normal", False)].input_tokens == 100
        assert by_key[(slot, "normal", True)].request_count == 7
        assert by_key[(slot + QUARTER_SLOT_SECONDS, "warmup", False)].request_count == 1

        rows, _ = await repo.read_demand(since_epoch=slot, until_epoch=slot + QUARTER_SLOT_SECONDS)
        assert len(rows) == 2


@pytest.mark.asyncio
async def test_empty_add_batches_are_noops(db_setup):
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly([])
        await repo.add_errors([])
        await repo.add_demand([])
        await session.commit()
    async with SessionLocal() as session:
        count = len((await session.execute(select(RequestUsageHourlyRollup))).scalars().all())
        assert count == 0


# --- Hourly fold pass ------------------------------------------------------


def _make_account(account_id: str, email: str, chatgpt_account_id: str | None = None) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=email,
        plan_type="plus",
        chatgpt_account_id=chatgpt_account_id,
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


async def _add_log(
    logs_repo: RequestLogsRepository,
    *,
    account_id: str | None,
    request_id: str,
    requested_at: datetime,
    input_tokens: int | None = 100,
    output_tokens: int | None = 50,
    reasoning_tokens: int | None = None,
    cached_input_tokens: int | None = 0,
    cost_usd: float | None = 0.01,
    status: str = "success",
    error_code: str | None = None,
    request_kind: str = "normal",
    service_tier: str | None = None,
    api_key_id: str | None = None,
    model: str = "gpt-5.1-codex",
    conversation_id: str | None = None,
):
    return await logs_repo.add_log(
        account_id=account_id,
        request_id=request_id,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        cached_input_tokens=cached_input_tokens,
        latency_ms=100,
        status=status,
        error_code=error_code,
        requested_at=requested_at,
        cost_usd=cost_usd,
        request_kind=request_kind,
        service_tier=service_tier,
        api_key_id=api_key_id,
        conversation_id=conversation_id,
    )


async def _add_orphan_deleted_log(
    session,
    *,
    request_id: str,
    requested_at: datetime,
    status: str = "success",
    error_code: str | None = None,
    input_tokens: int = 10,
    output_tokens: int = 5,
) -> None:
    session.add(
        RequestLog(
            account_id=None,
            request_id=request_id,
            model="gpt-5.1-codex",
            status=status,
            error_code=error_code,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            requested_at=requested_at,
            deleted_at=requested_at + timedelta(hours=1),
        )
    )
    await session.commit()


async def _dump_all_rollups():
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        hourly, watermark = await repo.read_hourly()
        errors, _ = await repo.read_errors()
        demand, _ = await repo.read_demand()
        return (
            sorted(
                hourly,
                key=lambda r: (
                    r.bucket_epoch,
                    *map(str, (r.account_id, r.api_key_id, r.model, r.service_tier, r.request_kind, r.is_deleted)),
                ),
            ),
            sorted(errors, key=lambda r: (r.bucket_epoch, r.account_id, r.error_code)),
            sorted(
                demand,
                key=lambda r: (
                    r.slot_epoch,
                    r.account_id,
                    r.api_key_id,
                    r.model,
                    r.reasoning_effort,
                    r.request_kind,
                    r.status,
                    str(r.is_deleted),
                ),
            ),
            watermark,
        )


def _hourly_target(now: datetime) -> datetime:
    return floor_to_hour(now - FOLD_LAG)


@pytest.mark.asyncio
async def test_hourly_fold_folds_dimensions_and_measures(db_setup):
    now = utcnow()
    hour0 = floor_to_hour(now - timedelta(days=3))
    hour1 = hour0 + timedelta(hours=1)
    hour2 = hour0 + timedelta(hours=2)
    hour3 = hour0 + timedelta(hours=3)
    hour4 = hour0 + timedelta(hours=4)
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_f", "fold-ts@example.com"))
        logs = RequestLogsRepository(session)
        # hour0, slot 0: success with cached tokens (clamped to input).
        await _add_log(
            logs,
            account_id="acc_f",
            request_id="r_a",
            requested_at=hour0 + timedelta(seconds=300),
            input_tokens=100,
            output_tokens=50,
            cached_input_tokens=120,
            cost_usd=0.01,
        )
        # hour0, slot 1: reasoning-only error row with NULL cost/cached.
        # Inserted directly: add_log always derives a cost, and a true NULL
        # cost row is what exercises the cost_count fold semantics.
        session.add(
            RequestLog(
                account_id="acc_f",
                request_id="r_b",
                model="gpt-5.1-codex",
                status="error",
                error_code="upstream_500",
                input_tokens=200,
                output_tokens=None,
                reasoning_tokens=30,
                cached_input_tokens=None,
                cost_usd=None,
                requested_at=hour0 + timedelta(seconds=960),
            )
        )
        await session.commit()
        # hour0, own model bucket: cancelled (client-disconnect) terminals —
        # counted in request_count and cancelled_count, kept OUT of
        # error_count and the error satellite (#1552).
        for index in range(2):
            await _add_log(
                logs,
                account_id="acc_f",
                request_id=f"r_cancelled_{index}",
                requested_at=hour0 + timedelta(seconds=400 + index * 30),
                model="gpt-5.6-cx",
                status="cancelled",
                error_code="client_disconnected",
            )
        # hour1: warmup kind is folded verbatim (reads filter by dimension),
        # plus a cached>input clamp case.
        await _add_log(
            logs,
            account_id="acc_f",
            request_id="r_warm",
            requested_at=hour1 + timedelta(seconds=60),
            request_kind="warmup",
            input_tokens=777,
        )
        await _add_log(
            logs,
            account_id="acc_f",
            request_id="r_clamp",
            requested_at=hour1 + timedelta(seconds=120),
            input_tokens=10,
            output_tokens=20,
            cached_input_tokens=50,
            cost_usd=0.02,
        )
        # hour1, distinct model bucket: NULL input with cached tokens — the
        # clamp keeps the cached value (`cached_input_tokens_from_log` only
        # clamps to input when input is present), it must not zero it.
        await _add_log(
            logs,
            account_id="acc_f",
            request_id="r_null_input",
            requested_at=hour1 + timedelta(seconds=180),
            model="gpt-5.3-mini",
            input_tokens=None,
            output_tokens=8,
            cached_input_tokens=30,
            cost_usd=0.001,
        )
        # hour2: service_tier and api_key_id dimensions.
        await _add_log(
            logs,
            account_id="acc_f",
            request_id="r_tier",
            requested_at=hour2 + timedelta(seconds=60),
            service_tier="flex",
            api_key_id="key_1",
        )
        # hour3: duplicate rows sharing (account, request_id, requested_at):
        # the hourly fold does NOT dedupe (#904 dedupe is a lifetime-rollup
        # semantic); both raw rows count, matching the raw read paths.
        dup_at = hour3 + timedelta(seconds=90)
        await _add_log(logs, account_id="acc_f", request_id="r_dup", requested_at=dup_at, input_tokens=5)
        await _add_log(logs, account_id="acc_f", request_id="r_dup", requested_at=dup_at, input_tokens=7)
        # hour4: orphaned soft-deleted error row (NULL account, deleted_at
        # set) — counted under the ('' , is_deleted) dimensions, and INCLUDED
        # in the error satellite (top-error reads include deleted rows).
        await _add_orphan_deleted_log(
            session,
            request_id="r_orphan",
            requested_at=hour4 + timedelta(seconds=30),
            status="error",
            error_code="timeout",
        )
        # Live tail: young row stays unfolded.
        await _add_log(logs, account_id="acc_f", request_id="r_new", requested_at=now, input_tokens=1)

    committed = await run_hourly_fold_pass(now=now)
    assert committed >= 1

    hourly, errors, demand, watermark = await _dump_all_rollups()
    assert watermark == _hourly_target(now)
    assert epoch_seconds(watermark) % HOURLY_BUCKET_SECONDS == 0

    by_key = {
        (r.bucket_epoch, r.account_id, r.api_key_id, r.model, r.service_tier, r.request_kind, r.is_deleted): r
        for r in hourly
    }
    h0 = by_key[(epoch_seconds(hour0), "acc_f", _S, "gpt-5.1-codex", _S, "normal", False)]
    assert h0.request_count == 2
    assert h0.error_count == 1
    assert h0.cancelled_count == 0

    cancelled = by_key[(epoch_seconds(hour0), "acc_f", _S, "gpt-5.6-cx", _S, "normal", False)]
    assert cancelled.request_count == 2
    assert cancelled.error_count == 0
    assert cancelled.cancelled_count == 2
    assert h0.input_tokens == 300
    assert h0.output_tokens == 50
    assert h0.reasoning_tokens == 30
    assert h0.output_or_reasoning_tokens == 50 + 30
    assert h0.cached_input_tokens == 120
    assert h0.cached_input_tokens_clamped == 100  # min(120, 100) + 0
    assert h0.cost_usd == pytest.approx(0.01)
    assert h0.cost_count == 1

    warm = by_key[(epoch_seconds(hour1), "acc_f", _S, "gpt-5.1-codex", _S, "warmup", False)]
    assert warm.request_count == 1
    assert warm.input_tokens == 777

    clamp = by_key[(epoch_seconds(hour1), "acc_f", _S, "gpt-5.1-codex", _S, "normal", False)]
    assert clamp.cached_input_tokens == 50
    assert clamp.cached_input_tokens_clamped == 10  # min(50, 10)

    null_input = by_key[(epoch_seconds(hour1), "acc_f", _S, "gpt-5.3-mini", _S, "normal", False)]
    assert null_input.input_tokens == 0
    assert null_input.cached_input_tokens == 30
    assert null_input.cached_input_tokens_clamped == 30  # NULL input keeps cached

    tier = by_key[(epoch_seconds(hour2), "acc_f", "key_1", "gpt-5.1-codex", "flex", "normal", False)]
    assert tier.request_count == 1

    dup = by_key[(epoch_seconds(hour3), "acc_f", _S, "gpt-5.1-codex", _S, "normal", False)]
    assert dup.request_count == 2
    assert dup.input_tokens == 12

    orphan = by_key[(epoch_seconds(hour4), _S, _S, "gpt-5.1-codex", _S, "normal", True)]
    assert orphan.request_count == 1
    assert orphan.error_count == 1

    # No row for the live-tail log's hour.
    tail_bucket = epoch_seconds(floor_to_hour(now))
    assert not any(r.bucket_epoch == tail_bucket for r in hourly)

    # The cancelled rows carry error_code=client_disconnected but never
    # reach the error satellite: they are not errors.
    error_keys = {(r.bucket_epoch, r.account_id, r.error_code): r.error_count for r in errors}
    assert error_keys == {
        (epoch_seconds(hour0), "acc_f", "upstream_500"): 1,
        (epoch_seconds(hour4), _S, "timeout"): 1,
    }

    # Demand keeps the FULL legacy grain (slot, account, api_key, model,
    # reasoning_effort, kind, status, is_deleted): `_bin_demand_units` takes
    # max() per bin, so a coarser fold would change forecasts.
    demand_keys = {
        (
            r.slot_epoch,
            r.account_id,
            r.api_key_id,
            r.model,
            r.reasoning_effort,
            r.request_kind,
            r.status,
            r.is_deleted,
        ): r
        for r in demand
    }
    slot_a = demand_keys[(epoch_seconds(hour0), "acc_f", _S, "gpt-5.1-codex", _S, "normal", "success", False)]
    assert slot_a.request_count == 1
    assert slot_a.input_tokens == 100
    assert slot_a.output_or_reasoning_tokens == 50
    assert slot_a.cached_input_tokens == 120
    assert slot_a.cost_usd == pytest.approx(0.01)
    # Same slot arithmetic, but the error row lands in its own bin (status
    # is a demand dimension).
    slot_b = demand_keys[
        (epoch_seconds(hour0) + QUARTER_SLOT_SECONDS, "acc_f", _S, "gpt-5.1-codex", _S, "normal", "error", False)
    ]
    assert slot_b.request_count == 1
    assert slot_b.output_or_reasoning_tokens == 30
    assert (epoch_seconds(hour1), "acc_f", _S, "gpt-5.1-codex", _S, "warmup", "success", False) in demand_keys
    assert (epoch_seconds(hour2), "acc_f", "key_1", "gpt-5.1-codex", _S, "normal", "success", False) in demand_keys
    assert (epoch_seconds(hour4), _S, _S, "gpt-5.1-codex", _S, "normal", "error", True) in demand_keys
    # The demand grain keeps the full status split, so the cancelled rows
    # land in their own status bin (the dashboard cancelled breakdown reads
    # this grain across all folded history).
    cancelled_slot = demand_keys[(epoch_seconds(hour0), "acc_f", _S, "gpt-5.6-cx", _S, "normal", "cancelled", False)]
    assert cancelled_slot.request_count == 2


@pytest.mark.asyncio
async def test_hourly_fold_is_idempotent(db_setup):
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_idem_ts", "idem-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_idem_ts", request_id="r_1", requested_at=hour + timedelta(seconds=5))
        await _add_log(
            logs,
            account_id="acc_idem_ts",
            request_id="r_2",
            requested_at=hour + timedelta(seconds=10),
            status="error",
            error_code="boom",
        )

    assert await run_hourly_fold_pass(now=now) >= 1
    first = await _dump_all_rollups()
    assert await run_hourly_fold_pass(now=now) == 0
    assert await _dump_all_rollups() == first


@pytest.mark.asyncio
async def test_lifecycle_mirror_handles_thousands_of_folded_rows(db_setup):
    """A long-lived account's lifecycle mirror rekeys its ENTIRE folded
    history in one transaction. The merge-add upserts must chunk: asyncpg
    rejects statements over 32,767 bind parameters, which the 17-column
    hourly upsert reaches at ~1,900 unchunked rows."""
    await _bootstrap_state()
    rows = [
        _hourly_row(bucket_epoch=_HOUR + 3600 * index, account_id="acc_big", request_count=1) for index in range(2500)
    ]
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(rows)
        await session.commit()

    async with SessionLocal() as session:
        await lock_fold_state(session)
        await mirror_account_soft_delete_into_time_rollups(session, "acc_big")
        await session.commit()

    async with SessionLocal() as session:
        moved, _ = await RequestUsageTimeRollupRepository(session).read_hourly()
    assert len(moved) == 2500
    assert all(row.account_id == DIMENSION_SENTINEL and row.is_deleted for row in moved)
    assert sum(row.request_count for row in moved) == 2500


@pytest.mark.asyncio
async def test_top_error_empty_code_winner_coerces_to_none(db_setup):
    """The nullable error_code column permits '' on non-success rows; the
    legacy single-statement reader returned None when the top row's code was
    falsy. Both the folded satellite and the raw tail must reproduce that."""
    now = utcnow()
    folded_hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_te", "top-error-ts@example.com"))
        logs = RequestLogsRepository(session)
        for index, (at, code) in enumerate(
            [
                (folded_hour + timedelta(seconds=10), ""),
                (folded_hour + timedelta(seconds=20), ""),
                (folded_hour + timedelta(seconds=30), "boom"),
                (now - timedelta(minutes=3), ""),
                (now - timedelta(minutes=2), ""),
                (now - timedelta(minutes=1), "boom"),
            ]
        ):
            await _add_log(
                logs,
                account_id="acc_te",
                request_id=f"r_te_{index}",
                requested_at=at,
                status="error",
                error_code=code,
            )

    assert await run_hourly_fold_pass(now=now) >= 1
    async with SessionLocal() as session:
        logs = RequestLogsRepository(session)
        # Folded-side winner is '' (2 vs 1) → None, exactly like the legacy
        # `row[0] if row and row[0] else None`.
        assert await logs.top_error_between(folded_hour, folded_hour + timedelta(hours=1)) is None
        # Raw-tail winner is '' as well → None.
        assert await logs.top_error_between(now - timedelta(minutes=10), now) is None
        # When the empty code loses, the real code wins as before.
        assert await logs.top_error_between(folded_hour + timedelta(seconds=25), folded_hour + timedelta(hours=1)) == (
            "boom"
        )


@pytest.mark.asyncio
async def test_activity_and_top_error_exclude_cancelled_terminals(db_setup):
    """Regression for #1552 at the dashboard-overview read paths: cancelled
    (client-disconnect) rows on BOTH sides of the fold boundary stay in the
    request total, leave the error numerator and top_error, and surface as
    the demand-grain-sourced cancelled count. Historical error-satellite rows
    folded under the legacy `status != 'success'` filter still carry
    client_disconnected counts — the read must drop that code."""
    now = utcnow()
    folded_hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_cx", "cancelled-ts@example.com"))
        logs = RequestLogsRepository(session)
        # Folded side: 1 success, 2 cancelled, 1 genuine error.
        await _add_log(logs, account_id="acc_cx", request_id="r_cx_ok", requested_at=folded_hour)
        for index in range(2):
            await _add_log(
                logs,
                account_id="acc_cx",
                request_id=f"r_cx_folded_{index}",
                requested_at=folded_hour + timedelta(seconds=30 + index),
                status="cancelled",
                error_code="client_disconnected",
            )
        await _add_log(
            logs,
            account_id="acc_cx",
            request_id="r_cx_err",
            requested_at=folded_hour + timedelta(seconds=90),
            status="error",
            error_code="upstream_500",
        )
        # Raw tail: 1 more cancelled row.
        await _add_log(
            logs,
            account_id="acc_cx",
            request_id="r_cx_tail",
            requested_at=now - timedelta(minutes=1),
            status="cancelled",
            error_code="client_disconnected",
        )

    assert await run_hourly_fold_pass(now=now) >= 1

    # Simulate a bucket folded BEFORE this release: the legacy error fold
    # counted cancelled rows, so old satellite rows carry the code.
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_errors(
            [
                HourlyErrorRollupRow(
                    bucket_epoch=epoch_seconds(folded_hour),
                    account_id="acc_cx",
                    error_code="client_disconnected",
                    error_count=200,
                )
            ]
        )
        await session.commit()

    since = folded_hour - timedelta(hours=1)
    async with SessionLocal() as session:
        logs = RequestLogsRepository(session)
        activity = await logs.aggregate_activity_between(since, now)
        assert activity.request_count == 5
        assert activity.error_count == 1
        assert activity.cancelled_count == 3
        assert await logs.top_error_between(since, now) == "upstream_500"


@pytest.mark.asyncio
async def test_first_fold_pass_repairs_legacy_folded_rollout_window(db_setup):
    """Rolling-upgrade flip-flop defense (#1552): with the persisted
    `upgrade_repair_from` marker already NULL (new-code bootstrap, or a
    completed marker repair), a legacy leader that regains fold leadership
    mid-rollout can still write legacy buckets (cancelled counted in
    error_count, cancelled_count 0, client_disconnected in the error
    satellite). Each new-code process's first hourly fold pass must refold
    the trailing UPGRADE_REPAIR_WINDOW from raw — without touching buckets
    below the surviving-raw clamp."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(hours=30))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_rw_fix", "rollout-fix@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_rw_fix", request_id="r_fix_ok", requested_at=hour)
        for index in range(2):
            await _add_log(
                logs,
                account_id="acc_rw_fix",
                request_id=f"r_fix_cx_{index}",
                requested_at=hour + timedelta(seconds=30 + index),
                status="cancelled",
                error_code="client_disconnected",
            )
        await _add_log(
            logs,
            account_id="acc_rw_fix",
            request_id="r_fix_err",
            requested_at=hour + timedelta(seconds=90),
            status="error",
            error_code="upstream_500",
        )

    time_rollup_module._upgrade_repair_done = True  # fold without the repair first
    assert await run_hourly_fold_pass(now=now) >= 1

    # Simulate the bucket having been folded by a LEGACY replica after the
    # migration: old error fold, no cancelled split, cancelled disconnects
    # in the error satellite. Also plant an orphaned rollup bucket BELOW the
    # earliest surviving raw row (retention-pruned history) inside the
    # repair span — the raw clamp must leave it untouched.
    orphan_epoch = epoch_seconds(hour - timedelta(hours=2))
    async with SessionLocal() as session:
        await session.execute(
            update(RequestUsageHourlyRollup)
            .where(RequestUsageHourlyRollup.bucket_epoch == epoch_seconds(hour))
            .values(error_count=3, cancelled_count=0)
        )
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_errors(
            [
                HourlyErrorRollupRow(
                    bucket_epoch=epoch_seconds(hour),
                    account_id="acc_rw_fix",
                    error_code="client_disconnected",
                    error_count=2,
                )
            ]
        )
        await repo.add_hourly([_hourly_row(orphan_epoch, account_id="acc_rw_fix", request_count=5, error_count=5)])
        await session.commit()

    # New code's first pass (one-shot flag re-armed) repairs the window even
    # though the watermark is already at target (no forward slice to fold).
    time_rollup_module._upgrade_repair_done = False
    await run_hourly_fold_pass(now=now)
    time_rollup_module._upgrade_repair_done = True

    hourly, errors, _demand, _watermark = await _dump_all_rollups()
    repaired = next(r for r in hourly if r.bucket_epoch == epoch_seconds(hour))
    assert repaired.request_count == 4
    assert repaired.error_count == 1
    assert repaired.cancelled_count == 2
    error_keys = {(r.bucket_epoch, r.error_code): r.error_count for r in errors}
    assert error_keys == {(epoch_seconds(hour), "upstream_500"): 1}
    orphan = next(r for r in hourly if r.bucket_epoch == orphan_epoch)
    assert orphan.request_count == 5
    assert orphan.error_count == 5


@pytest.mark.asyncio
async def test_upgrade_repair_marker_covers_multi_slice_legacy_advance(db_setup):
    """Rolling-upgrade fence, marker path (#1552): a legacy leader can
    advance up to TS_MAX_SLICES_PER_PASS x TS_FOLD_SLICE in one pass, so no
    fixed trailing window covers its damage. The persisted
    `upgrade_repair_from` marker (stamped by the migration, epoch-defaulted
    for old-code bootstraps) makes new code refold the exact suspect range
    `[marker, watermark)` in chunks — persisting progress through the
    marker — and clear it to NULL when done."""
    now = utcnow()
    # Two legacy-corrupted buckets more than one TS_FOLD_SLICE (48h) apart:
    # the far one is unreachable by the trailing flip-flop window alone.
    hour_far = floor_to_hour(now - timedelta(hours=70))
    hour_near = floor_to_hour(now - timedelta(hours=30))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_mk", "marker-fix@example.com"))
        logs = RequestLogsRepository(session)
        for label, hour in (("far", hour_far), ("near", hour_near)):
            await _add_log(logs, account_id="acc_mk", request_id=f"r_mk_{label}_ok", requested_at=hour)
            for index in range(2):
                await _add_log(
                    logs,
                    account_id="acc_mk",
                    request_id=f"r_mk_{label}_cx_{index}",
                    requested_at=hour + timedelta(seconds=30 + index),
                    status="cancelled",
                    error_code="client_disconnected",
                )
            await _add_log(
                logs,
                account_id="acc_mk",
                request_id=f"r_mk_{label}_err",
                requested_at=hour + timedelta(seconds=90),
                status="error",
                error_code="upstream_500",
            )

    time_rollup_module._upgrade_repair_done = True  # fold without the repair first
    assert await run_hourly_fold_pass(now=now) >= 1

    # Rewrite BOTH buckets to the legacy fold and arm the marker as the
    # migration would have (stamped at the pre-rollout watermark, before a
    # legacy leader advanced ~70h of slices past it).
    marker = floor_to_hour(now - timedelta(hours=72))
    async with SessionLocal() as session:
        for hour in (hour_far, hour_near):
            await session.execute(
                update(RequestUsageHourlyRollup)
                .where(RequestUsageHourlyRollup.bucket_epoch == epoch_seconds(hour))
                .values(error_count=3, cancelled_count=0)
            )
        await RequestUsageTimeRollupRepository(session).add_errors(
            [
                HourlyErrorRollupRow(
                    bucket_epoch=epoch_seconds(hour),
                    account_id="acc_mk",
                    error_code="client_disconnected",
                    error_count=2,
                )
                for hour in (hour_far, hour_near)
            ]
        )
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=marker))
        await session.commit()

    time_rollup_module._upgrade_repair_done = False
    await run_hourly_fold_pass(now=now)
    time_rollup_module._upgrade_repair_done = True

    hourly, errors, _demand, _watermark = await _dump_all_rollups()
    for hour in (hour_far, hour_near):
        repaired = next(r for r in hourly if r.bucket_epoch == epoch_seconds(hour))
        assert repaired.request_count == 4
        assert repaired.error_count == 1
        assert repaired.cancelled_count == 2
    error_keys = {(r.bucket_epoch, r.error_code): r.error_count for r in errors}
    assert error_keys == {
        (epoch_seconds(hour_far), "upstream_500"): 1,
        (epoch_seconds(hour_near), "upstream_500"): 1,
    }
    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        assert state.upgrade_repair_from is None


@pytest.mark.asyncio
async def test_model_rewrite_skips_folded_rows(db_setup):
    """`update_model_for_request` must never rewrite rows below ANY rollup
    watermark (the bound is max(lifetime, hourly)): model is a folded
    dimension and cost a folded measure, so a pre-watermark rewrite (a
    client-reused request id colliding with old traffic) would silently
    diverge the permanent rollups from raw."""
    now = utcnow()
    old_at = floor_to_hour(now - timedelta(days=3)) + timedelta(seconds=30)
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_rw", "rewrite-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_rw", request_id="r_rw", requested_at=old_at)
        await _add_log(logs, account_id="acc_rw", request_id="r_rw", requested_at=now)

    assert await run_hourly_fold_pass(now=now) >= 1
    # Make the watermarks DIVERGE (lifetime two hours ahead) and add a row
    # between them: folded by the lifetime rollup but not yet by the hourly
    # one, it must still be skipped — the gate is the max, not the min.
    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        hourly_watermark = state.hourly_folded_through
        await session.execute(
            update(AccountUsageRollupState)
            .where(AccountUsageRollupState.id == 1)
            .values(folded_through=hourly_watermark + timedelta(hours=2))
        )
        await session.commit()
    between_at = hourly_watermark + timedelta(minutes=30)
    # Exactly AT the lifetime watermark: the lifetime fold interval is
    # `(start, end]`, so this row is already folded and must be skipped too.
    at_lifetime = hourly_watermark + timedelta(hours=2)
    async with SessionLocal() as session:
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_rw", request_id="r_rw", requested_at=between_at)
        await _add_log(logs, account_id="acc_rw", request_id="r_rw", requested_at=at_lifetime)

    async with SessionLocal() as session:
        updated = await RequestLogsRepository(session).update_model_for_request("r_rw", "gpt-image-1")
    assert updated == 1  # the live-tail row only

    async with SessionLocal() as session:
        model_rows = (await session.execute(select(RequestLog.requested_at, RequestLog.model))).all()
        models_by_age = {requested_at: model for requested_at, model in model_rows}
    assert models_by_age[old_at] == "gpt-5.1-codex"  # below both watermarks
    assert models_by_age[between_at] == "gpt-5.1-codex"  # below the lifetime watermark
    assert models_by_age[at_lifetime] == "gpt-5.1-codex"  # AT the inclusive lifetime watermark
    assert models_by_age[now] == "gpt-image-1"

    # The folded hourly bucket still carries the original model dimension.
    hourly, _, _, _ = await _dump_all_rollups()
    assert {r.model for r in hourly} == {"gpt-5.1-codex"}

    # A rewrite matching nothing must release the fold-state lock cleanly
    # (regression guard for the early-return path).
    async with SessionLocal() as session:
        assert await RequestLogsRepository(session).update_model_for_request("r_missing", "gpt-image-1") == 0
    assert await run_hourly_fold_pass(now=now) == 0


@pytest.mark.asyncio
async def test_hourly_fold_crash_resumes_without_double_counting(db_setup, monkeypatch):
    """A crash between slice commits must resume exactly where it left off:
    the committed prefix stays, the interrupted slice re-runs from scratch
    (DELETE-then-INSERT), and the final state equals an uninterrupted run."""
    monkeypatch.setattr(time_rollup_module, "TS_FOLD_SLICE", timedelta(hours=24))
    now = utcnow()
    seeded = 0
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_crash", "crash-ts@example.com"))
        logs = RequestLogsRepository(session)
        for day in (6, 5, 4, 3, 2):
            hour = floor_to_hour(now - timedelta(days=day))
            await _add_log(
                logs,
                account_id="acc_crash",
                request_id=f"r_d{day}",
                requested_at=hour + timedelta(seconds=60),
                input_tokens=100,
            )
            seeded += 1

    original = time_rollup_module._fold_next_hourly_slice
    calls = {"count": 0}

    async def _flaky(session, target):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("injected crash")
        return await original(session, target)

    monkeypatch.setattr(time_rollup_module, "_fold_next_hourly_slice", _flaky)
    with pytest.raises(RuntimeError, match="injected crash"):
        await run_hourly_fold_pass(now=now)

    _, _, _, watermark_after_crash = await _dump_all_rollups()
    assert watermark_after_crash is not None
    assert datetime(1970, 1, 1) < watermark_after_crash < _hourly_target(now)

    monkeypatch.setattr(time_rollup_module, "_fold_next_hourly_slice", original)
    assert await run_hourly_fold_pass(now=now) >= 1

    hourly, _, demand, watermark = await _dump_all_rollups()
    assert watermark == _hourly_target(now)
    assert sum(r.request_count for r in hourly) == seeded
    assert sum(r.input_tokens for r in hourly) == seeded * 100
    assert sum(r.request_count for r in demand) == seeded

    # And the resumed state is a fixed point: re-running changes nothing.
    resumed = await _dump_all_rollups()
    assert await run_hourly_fold_pass(now=now) == 0
    assert await _dump_all_rollups() == resumed


@pytest.mark.asyncio
async def test_hourly_backfill_progresses_across_capped_passes(db_setup, monkeypatch):
    """The per-pass slice cap paces the initial backfill: one pass folds at
    most TS_MAX_SLICES_PER_PASS slices and the next pass resumes from the
    committed watermark until history is exhausted."""
    monkeypatch.setattr(time_rollup_module, "TS_FOLD_SLICE", timedelta(hours=24))
    monkeypatch.setattr(time_rollup_module, "TS_MAX_SLICES_PER_PASS", 2)
    now = utcnow()
    seeded = 0
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_pace", "pace-ts@example.com"))
        logs = RequestLogsRepository(session)
        for day in (8, 7, 6, 5, 4, 3, 2):
            hour = floor_to_hour(now - timedelta(days=day))
            await _add_log(
                logs, account_id="acc_pace", request_id=f"r_p{day}", requested_at=hour + timedelta(seconds=30)
            )
            seeded += 1

    committed_first = await run_hourly_fold_pass(now=now)
    assert committed_first == 2  # capped
    _, _, _, watermark = await _dump_all_rollups()
    assert watermark < _hourly_target(now)  # not done yet

    passes = 1
    while watermark < _hourly_target(now):
        assert passes < 10, "backfill did not converge"
        committed = await run_hourly_fold_pass(now=now)
        assert committed >= 1
        _, _, _, watermark = await _dump_all_rollups()
        passes += 1

    hourly, _, _, _ = await _dump_all_rollups()
    assert sum(r.request_count for r in hourly) == seeded
    assert await run_hourly_fold_pass(now=now) == 0


@pytest.mark.asyncio
async def test_hourly_fold_boundary_attribution_and_lag(db_setup):
    now = utcnow()
    target = _hourly_target(now)
    boundary = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_edge", "edge-ts@example.com"))
        logs = RequestLogsRepository(session)
        # Exactly on an hour boundary: belongs to the bucket it STARTS.
        await _add_log(logs, account_id="acc_edge", request_id="r_on", requested_at=boundary)
        # Last instant of the previous bucket.
        await _add_log(logs, account_id="acc_edge", request_id="r_before", requested_at=boundary - timedelta(seconds=1))
        # Exactly AT the fold target: half-open [start, target) leaves it in
        # the live tail.
        await _add_log(logs, account_id="acc_edge", request_id="r_at_target", requested_at=target)
        # Younger than FOLD_LAG: untouched.
        await _add_log(logs, account_id="acc_edge", request_id="r_young", requested_at=now - timedelta(hours=2))

    await run_hourly_fold_pass(now=now)

    hourly, _, _, watermark = await _dump_all_rollups()
    assert watermark == target
    buckets = {r.bucket_epoch: r.request_count for r in hourly}
    assert buckets == {
        epoch_seconds(boundary): 1,
        epoch_seconds(boundary) - HOURLY_BUCKET_SECONDS: 1,
    }


@pytest.mark.asyncio
async def test_hourly_fold_empty_history_advances_watermark(db_setup):
    """No raw rows below the target: the pass advances the watermark in one
    hop (keeping readers' tail windows and the retention min-gate current)
    without writing any rollup rows."""
    now = utcnow()
    assert await run_hourly_fold_pass(now=now) == 1
    hourly, errors, demand, watermark = await _dump_all_rollups()
    assert (hourly, errors, demand) == ([], [], [])
    assert watermark == _hourly_target(now)
    assert await run_hourly_fold_pass(now=now) == 0


@pytest.mark.asyncio
async def test_hourly_fold_jumps_empty_prefix_and_gaps(db_setup):
    """Sparse history (empty prefix before the first row, week-long gap in
    the middle) folds in a handful of slices — passes never walk empty
    48-hour windows one by one."""
    now = utcnow()
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_gap", "gap-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(
            logs,
            account_id="acc_gap",
            request_id="r_ancient",
            requested_at=floor_to_hour(now - timedelta(days=400)) + timedelta(seconds=10),
        )
        await _add_log(
            logs,
            account_id="acc_gap",
            request_id="r_recent",
            requested_at=floor_to_hour(now - timedelta(days=2)) + timedelta(seconds=10),
        )

    # Slice 1 covers the ancient row, slice 2 jumps the ~398-day gap to the
    # recent row, slice 3 advances the watermark to the target: 3 commits,
    # not ~200 empty windows.
    committed = await run_hourly_fold_pass(now=now)
    assert committed <= 3
    hourly, _, _, watermark = await _dump_all_rollups()
    assert watermark == _hourly_target(now)
    assert sum(r.request_count for r in hourly) == 2


# --- Account lifecycle mirrors --------------------------------------------


async def _seed_account_history(account_id: str, email: str, now: datetime, *, chatgpt_account_id=None) -> int:
    """Seed an account with two-day-old history that populates all three
    rollup tables once folded (a success row, and an error row carrying an
    api_key dimension). Returns the seeded request count. Does NOT fold —
    the watermark only moves forward, so callers must seed everything before
    the first fold."""
    hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(
            _make_account(account_id, email, chatgpt_account_id=chatgpt_account_id), merge_by_email=False
        )
        logs = RequestLogsRepository(session)
        await _add_log(
            logs,
            account_id=account_id,
            request_id=f"r_{account_id}_1",
            requested_at=hour + timedelta(seconds=30),
            input_tokens=100,
        )
        await _add_log(
            logs,
            account_id=account_id,
            request_id=f"r_{account_id}_2",
            requested_at=hour + timedelta(seconds=60),
            input_tokens=200,
            status="error",
            error_code="upstream_500",
            api_key_id="key_life",
        )
    return 2


@pytest.mark.asyncio
async def test_account_soft_delete_mirrors_folded_buckets(db_setup):
    """Soft account deletion retroactively detaches the account's WHOLE raw
    history (account_id=NULL, deleted_at=now); the folded buckets must move
    to the ('' , is_deleted=true) dimension — merged onto any pre-existing
    orphan bucket — or the time series and the (possibly pruned) raw diverge
    forever."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    # Pre-existing orphaned-deleted bucket in the SAME hour/model/kind (must
    # exist BEFORE the fold — the watermark only moves forward): the mirror
    # must merge-add onto it, not collide with it.
    async with SessionLocal() as session:
        await _add_orphan_deleted_log(
            session, request_id="r_pre_orphan", requested_at=hour + timedelta(seconds=90), input_tokens=7
        )
    await _seed_account_history("acc_soft", "soft-ts@example.com", now)
    await run_hourly_fold_pass(now=now)

    hourly_before, errors_before, demand_before, _ = await _dump_all_rollups()
    total_before = sum(r.request_count for r in hourly_before)
    error_total_before = sum(r.error_count for r in errors_before)

    async with SessionLocal() as session:
        assert await AccountsRepository(session).delete("acc_soft")

    hourly, errors, demand, _ = await _dump_all_rollups()
    # Totals preserved, no account-attributed rows left.
    assert sum(r.request_count for r in hourly) == total_before
    assert all(r.account_id == _S and r.is_deleted for r in hourly)
    merged = {r.api_key_id: r for r in hourly}
    assert merged[_S].request_count == 2  # orphan(1) + folded acc row(1)
    assert merged[_S].input_tokens == 100 + 7
    assert merged["key_life"].request_count == 1

    assert sum(r.error_count for r in errors) == error_total_before
    assert all(r.account_id == _S for r in errors)

    assert all(r.account_id == _S and r.is_deleted for r in demand)
    assert sum(r.request_count for r in demand) == total_before


@pytest.mark.asyncio
async def test_account_hard_delete_removes_folded_buckets(db_setup):
    now = utcnow()
    await _seed_account_history("acc_hard", "hard-ts@example.com", now)
    await run_hourly_fold_pass(now=now)
    hourly, errors, demand, _ = await _dump_all_rollups()
    assert hourly and errors and demand

    async with SessionLocal() as session:
        assert await AccountsRepository(session).delete("acc_hard", delete_history=True)

    hourly, errors, demand, _ = await _dump_all_rollups()
    assert (hourly, errors, demand) == ([], [], [])


@pytest.mark.asyncio
async def test_identity_merge_mirrors_folded_buckets(db_setup):
    """Duplicate-account consolidation reassigns the duplicate's raw logs to
    the canonical account; folded buckets must follow bucket-wise."""
    now = utcnow()
    await _seed_account_history("acc_can", "merge-ts@example.com", now, chatgpt_account_id="chatgpt_ts")
    await _seed_account_history("acc_can__copy", "merge-ts@example.com", now, chatgpt_account_id="chatgpt_ts")
    await run_hourly_fold_pass(now=now)

    async with SessionLocal() as session:
        reauth = _make_account("acc_can", "merge-ts@example.com", chatgpt_account_id="chatgpt_ts")
        saved = await AccountsRepository(session).upsert(reauth, merge_by_email=False, merge_by_chatgpt_identity=True)
        assert saved.id == "acc_can"

    hourly, errors, demand, _ = await _dump_all_rollups()
    assert {r.account_id for r in hourly} == {"acc_can"}
    assert {r.account_id for r in errors} == {"acc_can"}
    assert {r.account_id for r in demand} == {"acc_can"}
    # Same hour/dims from both accounts merged bucket-wise: totals add up.
    assert sum(r.request_count for r in hourly) == 4
    assert sum(r.error_count for r in errors) == 2


@pytest.mark.asyncio
async def test_soft_delete_racing_hourly_fold_loses_no_usage(db_setup):
    """Account deletion and a concurrent hourly fold serialize on the
    fold-state row lock: whichever commits first, every raw row's
    contribution ends up under the orphaned-deleted dimension after the next
    fold — never attributed to the deleted account, never dropped."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_race_ts", "race-ts@example.com"))
        logs = RequestLogsRepository(session)
        for index in range(4):
            await _add_log(
                logs,
                account_id="acc_race_ts",
                request_id=f"r_race_{index}",
                requested_at=hour + timedelta(minutes=index),
                input_tokens=250,
            )

    async def _delete():
        async with SessionLocal() as session:
            await AccountsRepository(session).delete("acc_race_ts")

    await asyncio.gather(run_hourly_fold_pass(now=now), _delete())
    # A second fold covers the ordering where the delete landed first (the
    # then-unfolded rows are folded from their post-delete raw state).
    await run_hourly_fold_pass(now=now)

    hourly, _, demand, _ = await _dump_all_rollups()
    assert sum(r.request_count for r in hourly) == 4
    assert sum(r.input_tokens for r in hourly) == 1000
    assert all(r.account_id == _S and r.is_deleted for r in hourly)
    assert sum(r.request_count for r in demand) == 4


@pytest.mark.asyncio
async def test_rewound_watermark_refold_converges(db_setup):
    """Escape hatch (spec: 'A rewound watermark self-heals'): resetting
    `hourly_folded_through` to epoch while raw history still exists makes the
    next passes re-fold to EXACTLY the same table contents — the defensive
    per-slice DELETE prevents both double counting and stale leftovers."""
    from sqlalchemy import update as sa_update

    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_rewind", "rewind-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_rewind", request_id="r_rw_1", requested_at=hour + timedelta(seconds=10))
        await _add_log(
            logs,
            account_id="acc_rewind",
            request_id="r_rw_2",
            requested_at=hour + timedelta(seconds=20),
            status="error",
            error_code="boom",
        )

    await run_hourly_fold_pass(now=now)
    baseline = await _dump_all_rollups()

    async with SessionLocal() as session:
        await session.execute(
            sa_update(AccountUsageRollupState)
            .where(AccountUsageRollupState.id == 1)
            .values(hourly_folded_through=datetime(1970, 1, 1))
        )
        await session.commit()

    assert await run_hourly_fold_pass(now=now) >= 1
    assert await _dump_all_rollups() == baseline


# --- Conversation presence satellite ---------------------------------------


async def _dump_conversation_rollups() -> list[tuple[int, str, str, bool, int]]:
    async with SessionLocal() as session:
        rows = (await session.execute(select(RequestConversationHourlyRollup))).scalars().all()
        return sorted(
            (row.bucket_epoch, row.conversation_id, row.account_id, row.is_deleted, row.request_count) for row in rows
        )


async def _conversation_activity(since: datetime, until: datetime) -> tuple[int, int]:
    async with SessionLocal() as session:
        activity = await RequestLogsRepository(session).aggregate_activity_between(since, until)
        return activity.conversation_count, activity.conversation_request_count


@pytest.mark.asyncio
async def test_conversation_fold_dedups_across_the_fold_boundary(db_setup):
    """A conversation with rows on both sides of the conversation watermark
    counts ONCE: the folded id and the raw-tail id merge through the UNION
    before COUNT(DISTINCT), while the request total stays additive. Warmup
    kinds and blank ids never enter the satellite."""
    now = utcnow()
    mid = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_conv", "conv-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(
            logs,
            account_id="acc_conv",
            request_id="r_cv_folded",
            requested_at=mid - timedelta(days=1),
            conversation_id="conv_x",
        )
        await _add_log(
            logs,
            account_id="acc_conv",
            request_id="r_cv_tail",
            requested_at=mid + timedelta(hours=1),
            conversation_id="conv_x",
        )
        await _add_log(
            logs,
            account_id="acc_conv",
            request_id="r_cv_warm",
            requested_at=mid - timedelta(days=1, hours=1),
            request_kind="warmup",
            conversation_id="conv_x",
        )
        await _add_log(
            logs,
            account_id="acc_conv",
            request_id="r_cv_blank",
            requested_at=mid - timedelta(days=1, hours=2),
            conversation_id=" \t",
        )

    window = (mid - timedelta(days=2), now)
    reference = await _conversation_activity(*window)
    assert reference == (1, 2)

    # Watermark lands exactly at `mid`: the first row folds, the second stays
    # in the live tail, and the metrics must not change.
    assert await run_conversation_fold_pass(now=mid + FOLD_LAG) >= 1
    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        assert state.conversation_folded_through == mid
    folded = await _dump_conversation_rollups()
    assert [(row[1], row[2], row[3], row[4]) for row in folded] == [("conv_x", "acc_conv", False, 1)]
    assert await _conversation_activity(*window) == reference

    # Idempotent fixed point at the same clock.
    assert await run_conversation_fold_pass(now=mid + FOLD_LAG) == 0
    assert await _dump_conversation_rollups() == folded


@pytest.mark.asyncio
async def test_conversation_bucket_series_rollup_matches_and_degrades(db_setup):
    """Hour-multiple display buckets are served rollup+tail and must equal
    the pre-fold (pure raw) series; non-hour-multiple buckets take the
    documented full-raw degrade path and must also be unchanged."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    since = hour - timedelta(days=1)
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_cser", "cser-ts@example.com"))
        logs = RequestLogsRepository(session)
        for index, (offset, conversation_id) in enumerate(
            [
                (timedelta(minutes=1), "conv_a"),
                (timedelta(minutes=2), "conv_a"),
                (timedelta(hours=1, minutes=1), "conv_a"),
                (timedelta(hours=1, minutes=2), "conv_b"),
            ]
        ):
            await _add_log(
                logs,
                account_id="acc_cser",
                request_id=f"r_cs_{index}",
                requested_at=hour + offset,
                conversation_id=conversation_id,
            )

    async def _series(bucket_seconds: int):
        async with SessionLocal() as session:
            rows = await RequestLogsRepository(session).aggregate_conversations_by_bucket(since, bucket_seconds)
            return [(row.bucket_epoch, row.conversation_count) for row in rows]

    hour_epoch = epoch_seconds(hour)
    before_hourly, before_odd = await _series(3600), await _series(5400)
    assert before_hourly == [(hour_epoch, 1), (hour_epoch + 3600, 2)]

    await run_conversation_fold_pass(now=now)
    assert await _series(3600) == before_hourly
    assert await _series(5400) == before_odd


@pytest.mark.asyncio
async def test_account_soft_delete_mirrors_conversation_presence(db_setup):
    """Soft deletion retroactively detaches the account's raw history
    (account_id=NULL, deleted_at=now); the folded presence must move to the
    orphaned-deleted dimension so the dashboard reads (deleted_at IS NULL)
    stop counting it while the reports reads (no deleted_at filter) keep it —
    exactly what the raw scan reports after the UPDATE."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    window = (hour - timedelta(hours=1), now)
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_csoft", "csoft-ts@example.com"))
        await AccountsRepository(session).upsert(_make_account("acc_ckeep", "ckeep-ts@example.com"))
        logs = RequestLogsRepository(session)
        for index in range(2):
            await _add_log(
                logs,
                account_id="acc_csoft",
                request_id=f"r_cd_{index}",
                requested_at=hour + timedelta(minutes=index),
                conversation_id="conv_del",
            )
        await _add_log(
            logs,
            account_id="acc_ckeep",
            request_id="r_ck",
            requested_at=hour + timedelta(minutes=5),
            conversation_id="conv_keep",
        )
    await run_conversation_fold_pass(now=now)

    async with SessionLocal() as session:
        assert await AccountsRepository(session).delete("acc_csoft")

    assert await _conversation_activity(*window) == (1, 1)  # conv_keep only
    async with SessionLocal() as session:
        summary = await ReportsRepository(session).aggregate_summary(*window)
    assert summary.conversation_count == 2  # reports include soft-deleted rows
    assert await _dump_conversation_rollups() == [
        (epoch_seconds(hour), "conv_del", _S, True, 2),
        (epoch_seconds(hour), "conv_keep", "acc_ckeep", False, 1),
    ]


@pytest.mark.asyncio
async def test_account_hard_delete_removes_conversation_presence(db_setup):
    """History deletion physically removes the account's raw rows; the mirror
    must remove exactly that account's folded presence — a conversation
    shared with a surviving account keeps the survivor's contribution, so
    the switched reads still equal a raw scan of what remains."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    window = (hour - timedelta(hours=1), now)
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_chard", "chard-ts@example.com"))
        await AccountsRepository(session).upsert(_make_account("acc_cother", "cother-ts@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(
            logs,
            account_id="acc_chard",
            request_id="r_ch_shared",
            requested_at=hour + timedelta(minutes=1),
            conversation_id="conv_shared",
        )
        await _add_log(
            logs,
            account_id="acc_cother",
            request_id="r_co_shared",
            requested_at=hour + timedelta(minutes=2),
            conversation_id="conv_shared",
        )
        await _add_log(
            logs,
            account_id="acc_chard",
            request_id="r_ch_only",
            requested_at=hour + timedelta(minutes=3),
            conversation_id="conv_only",
        )
    await run_conversation_fold_pass(now=now)
    assert await _conversation_activity(*window) == (2, 3)

    async with SessionLocal() as session:
        assert await AccountsRepository(session).delete("acc_chard", delete_history=True)

    assert await _conversation_activity(*window) == (1, 1)  # conv_shared via the survivor
    assert await _dump_conversation_rollups() == [
        (epoch_seconds(hour), "conv_shared", "acc_cother", False, 1),
    ]


@pytest.mark.asyncio
async def test_armed_upgrade_repair_marker_refolds_backfilled_cost_into_hourly(db_setup):
    """A cost backfill arms `upgrade_repair_from`; the next fold pass must
    actually repair the hourly and demand dollar sums, not merely record the
    marker.

    This is the second half of the GPT-6 Astra backfill's time-rollup repair
    (`20260909_000000_backfill_gpt_6_astra_costs`). That migration cannot
    patch hourly buckets directly -- it would have to reproduce their full
    dimension grain -- so it points the existing marker at the earliest
    repriced hour and relies on `_repair_next_upgrade_chunk` refolding the
    range from raw. Asserting only that the marker was set would leave the
    half that actually moves the numbers untested.

    Stages the real sequence: rows folded while their cost was NULL, then
    repriced underneath the watermark, then a fold pass.
    """

    del db_setup
    now = utcnow()
    # Beyond the trailing `UPGRADE_REPAIR_WINDOW` (48h) flip-flop defense, so
    # only the armed marker can reach this bucket. Without that distance the
    # trailing window would repair it anyway and the test would pass whether
    # or not the migration armed anything.
    hour = floor_to_hour(now - timedelta(hours=70))

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_bf", "backfill-repair@example.com"))
        logs = RequestLogsRepository(session)
        # Older surviving history, on an exact hour. `_repair_next_upgrade_chunk`
        # clamps its start to `ceil_hour(min(requested_at))` so it never deletes
        # buckets it cannot recompute from raw; without history behind the
        # repriced hour that clamp would skip the very bucket under repair.
        await _add_log(
            logs,
            account_id="acc_bf",
            request_id="r_bf_history",
            requested_at=hour - timedelta(hours=5),
            cost_usd=0.05,
        )
        # Folded while unpriced, exactly as native Astra traffic was.
        await _add_log(
            logs,
            account_id="acc_bf",
            request_id="r_bf_null",
            requested_at=hour + timedelta(minutes=1),
            cost_usd=None,
            model="gpt-6-astra",
        )
        # A row that was already priced at insert time in the same bucket.
        await _add_log(
            logs,
            account_id="acc_bf",
            request_id="r_bf_priced",
            requested_at=hour + timedelta(minutes=2),
            cost_usd=0.25,
            model="gpt-6-astra",
        )
        # `add_log` now resolves an Astra price, so force the historical
        # pre-backfill shape this repair exists for: cost genuinely NULL, and
        # the sibling holding exactly its insert-time price.
        await session.execute(update(RequestLog).where(RequestLog.request_id == "r_bf_null").values(cost_usd=None))
        await session.execute(update(RequestLog).where(RequestLog.request_id == "r_bf_priced").values(cost_usd=0.25))
        await session.commit()

    time_rollup_module._upgrade_repair_done = True  # fold first, without any repair
    assert await run_hourly_fold_pass(now=now) >= 1

    bucket = epoch_seconds(hour)
    hourly, _errors, demand, _watermark = await _dump_all_rollups()
    folded = [r for r in hourly if r.bucket_epoch == bucket]
    # Only the already-priced row contributed a dollar amount.
    assert sum(r.cost_usd for r in folded) == pytest.approx(0.25)
    assert sum(r.cost_count for r in folded) == 1

    # What the backfill migration does: reprice the NULL row underneath the
    # hourly watermark, then arm the repair marker at its hour.
    async with SessionLocal() as session:
        await session.execute(update(RequestLog).where(RequestLog.request_id == "r_bf_null").values(cost_usd=0.75))
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=hour))
        await session.commit()

    # The stale bucket still under-reports until the repair runs.
    hourly, _errors, _demand, _watermark = await _dump_all_rollups()
    assert sum(r.cost_usd for r in hourly if r.bucket_epoch == bucket) == pytest.approx(0.25)

    # NOTE: the latch is deliberately left SET here. A migration arms the
    # marker against an already-running process, which has long since latched,
    # so the fold pass must re-check the persisted marker rather than rely on
    # a restart. Forcing `_upgrade_repair_done = False` would hide exactly the
    # defect this asserts.
    assert time_rollup_module._upgrade_repair_done is True
    await run_hourly_fold_pass(now=now)

    hourly, _errors, demand, _watermark = await _dump_all_rollups()
    repaired = [r for r in hourly if r.bucket_epoch == bucket]
    # Both rows now counted: the repriced 0.75 plus the pre-existing 0.25.
    assert sum(r.cost_usd for r in repaired) == pytest.approx(1.0)
    assert sum(r.cost_count for r in repaired) == 2
    assert sum(r.request_count for r in repaired) == 2

    # The demand rollup folds cost_usd too and is repaired by the same chunk.
    repaired_demand = [r for r in demand if r.slot_epoch >= bucket and r.slot_epoch < bucket + HOURLY_BUCKET_SECONDS]
    assert sum(r.cost_usd for r in repaired_demand) == pytest.approx(1.0)

    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        # Marker cleared once the suspect range is fully repaired.
        assert state.upgrade_repair_from is None


async def _daily_rows_for_day(day_epoch: int) -> dict[str, tuple[float, int, int]]:
    async with SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(RequestUsageDailyRollup).where(RequestUsageDailyRollup.day_epoch == day_epoch)
                )
            )
            .scalars()
            .all()
        )
        return {row.model: (row.cost_usd, row.cost_count, row.request_count) for row in rows}


async def _fold_state_watermarks() -> tuple[datetime | None, datetime | None, datetime | None]:
    async with SessionLocal() as session:
        state = (
            await session.execute(select(AccountUsageRollupState).where(AccountUsageRollupState.id == 1))
        ).scalar_one()
        return state.hourly_folded_through, state.daily_folded_through, state.upgrade_repair_from


@pytest.mark.asyncio
async def test_upgrade_repair_mirrors_into_folded_daily_rows_and_daily_fold_pauses(db_setup):
    """F4: the upgrade repair mirrors each rewritten chunk into the
    already-folded daily rollups (in the repair transaction, as
    post-refold-minus-pre-refold deltas over the chunk window), and the
    daily fold pauses while a marker is outstanding.

    Stages the full sequence: rows folded (hourly + daily) while their cost
    was stale, then repriced underneath both watermarks with a simulated
    hourly-retention prune of a sibling hour, then a repair pass:

    - the repriced delta lands in the daily row of the already-folded day;
    - the pruned hour's daily contribution survives untouched (its raw and
      hourly rows are gone — only the chunk window's delta lands, never a
      re-fold, and the daily watermark is never rewound);
    - with the marker set and pending daily work (escape-hatch rewind of
      the daily watermark), `run_daily_fold_pass` neither folds nor moves
      its watermark; once the marker clears it resumes.
    """
    del db_setup
    # Pin the wall clock so the seeded geometry is deterministic: 10:00
    # today; `hour` is 12:00 three days earlier, `pruned_hour` 22:00 the
    # same day, history the evening before.
    now = utcnow().replace(hour=10, minute=0, second=0, microsecond=0)
    hour = floor_to_hour(now - timedelta(hours=70))
    day_epoch = epoch_seconds(floor_to_day(hour))
    pruned_hour = hour + timedelta(hours=10)

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_mirror", "repair-mirror@example.com"))
        logs = RequestLogsRepository(session)
        # History behind the repriced hour keeps the repair's raw clamp at
        # `hour` (it never deletes buckets it cannot recompute from raw).
        await _add_log(
            logs,
            account_id="acc_mirror",
            request_id="r_mir_history",
            requested_at=floor_to_day(hour) - timedelta(hours=5),
            cost_usd=0.05,
        )
        # Folded while unpriced, repriced underneath the watermark later.
        await _add_log(
            logs,
            account_id="acc_mirror",
            request_id="r_mir_null",
            requested_at=hour + timedelta(minutes=1),
            cost_usd=None,
            model="gpt-6-astra",
        )
        await _add_log(
            logs,
            account_id="acc_mirror",
            request_id="r_mir_priced",
            requested_at=hour + timedelta(minutes=2),
            cost_usd=0.25,
            model="gpt-6-astra",
        )
        # A priced sibling hour of the same day, folded into the daily row
        # and then retention-pruned out of raw + hourly below.
        await _add_log(
            logs,
            account_id="acc_mirror",
            request_id="r_mir_pruned",
            requested_at=pruned_hour,
            cost_usd=0.4,
        )
        await session.commit()
    # `add_log` resolves an Astra price for NULL-cost rows; force the
    # historical pre-backfill shape this repair exists for (as the armed-marker
    # test above does).
    async with SessionLocal() as session:
        await session.execute(update(RequestLog).where(RequestLog.request_id == "r_mir_null").values(cost_usd=None))
        await session.commit()

    time_rollup_module._upgrade_repair_done = True  # fold first, without any repair
    assert await run_hourly_fold_pass(now=now) >= 1
    assert await run_daily_fold_pass() >= 1
    hourly_wm, daily_wm, _marker = await _fold_state_watermarks()
    assert (await _daily_rows_for_day(day_epoch))["gpt-6-astra"] == pytest.approx((0.25, 1, 2), abs=1e-9)
    assert (await _daily_rows_for_day(day_epoch))["gpt-5.1-codex"] == pytest.approx((0.4, 1, 1), abs=1e-9)

    # Simulate hourly retention pruning the sibling hour (raw goes with it:
    # hourly always outlives raw), reprice the folded-NULL row, arm the
    # marker at its hour.
    async with SessionLocal() as session:
        await session.execute(delete(RequestLog).where(RequestLog.request_id == "r_mir_pruned"))
        await session.execute(
            delete(RequestUsageHourlyRollup).where(RequestUsageHourlyRollup.bucket_epoch == epoch_seconds(pruned_hour))
        )
        await session.execute(update(RequestLog).where(RequestLog.request_id == "r_mir_null").values(cost_usd=0.75))
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=hour))
        await session.commit()

    for _ in range(3):
        _hourly_wm, _daily_wm, marker = await _fold_state_watermarks()
        if marker is None:
            break
        await run_hourly_fold_pass(now=now)
    hourly_wm_after, daily_wm_after, marker = await _fold_state_watermarks()
    assert marker is None
    # Neither watermark moved: the repair never rewinds (or advances) them.
    assert hourly_wm_after == hourly_wm
    assert daily_wm_after == daily_wm

    # The repriced delta mirrored into the already-folded daily row...
    mirrored = await _daily_rows_for_day(day_epoch)
    assert mirrored["gpt-6-astra"] == pytest.approx((1.0, 2, 2), abs=1e-9)
    # ...and the pruned hour's contribution survived (no re-fold of hours
    # whose hourly rows are gone, no watermark rewind across them).
    assert mirrored["gpt-5.1-codex"] == pytest.approx((0.4, 1, 1), abs=1e-9)

    # While a marker is outstanding, the daily fold pauses: with pending
    # daily work (the documented escape-hatch rewind), no slice runs and
    # the watermark stays put.
    async with SessionLocal() as session:
        await session.execute(
            update(AccountUsageRollupState).values(
                daily_folded_through=floor_to_day(hour) + timedelta(days=1),
                upgrade_repair_from=hour,
            )
        )
        await session.commit()
    assert await run_daily_fold_pass() == 0
    assert (await _fold_state_watermarks())[1] == floor_to_day(hour) + timedelta(days=1)

    # Once the marker clears, the fold resumes; the already-folded days it
    # re-visits still carry the mirrored figures.
    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=None))
        await session.commit()
    assert await run_daily_fold_pass() >= 1
    resumed = await _daily_rows_for_day(day_epoch)
    assert resumed["gpt-6-astra"] == pytest.approx((1.0, 2, 2), abs=1e-9)
    assert resumed["gpt-5.1-codex"] == pytest.approx((0.4, 1, 1), abs=1e-9)


@pytest.mark.asyncio
async def test_upgrade_repair_daily_mirror_streams_in_batches(db_setup, monkeypatch):
    """The repair's daily mirror reads each side through ONE streamed
    execution of the grouped query, consumed in bounded batches (Kody rule:
    Bound Database Backfills by Batch Size and Parameter Limits): with the
    shared merge batch constant forced below the repair window's
    dimension-group count, the whole-window hourly GROUP BY runs exactly
    once per repair side (no OFFSET re-execution of the aggregation while
    the fold lock is held), and the mirrored daily rollups are exactly what
    a whole-window delta would produce — repriced groups show the corrected
    measures, and a group whose raw rows vanished between the original fold
    and the repair is subtracted down to zero (the subtract-only path a
    post-side-only delta silently kept stale)."""
    del db_setup
    # Force batch boundaries mid-window: 10 dimension groups over batches
    # of 3 groups each.
    monkeypatch.setattr(time_rollup_module, "_UPSERT_CHUNK_ROWS", 3)
    # One repair chunk: the 48h default slice would split the ~70h window
    # (and the grouped-query execution count with it).
    monkeypatch.setattr(time_rollup_module, "TS_FOLD_SLICE", timedelta(days=7))
    # Count the mirror's whole-window aggregations: pure SELECTs over the
    # hourly rollups carrying a GROUP BY (the fold's INSERT..SELECT folds
    # read the same table but start with INSERT INTO, and every other
    # statement in the pass is either DML or a different source table).
    grouped_statements: list[str] = []

    def _capture_grouped(_conn, _cursor, statement, *_rest):
        normalized = " ".join(statement.split()).upper()
        if (
            normalized.startswith("SELECT")
            and "FROM REQUEST_USAGE_HOURLY_ROLLUPS" in normalized
            and "GROUP BY" in normalized
        ):
            grouped_statements.append(statement)

    now = utcnow().replace(hour=10, minute=0, second=0, microsecond=0)
    hour = floor_to_hour(now - timedelta(hours=70))
    day_epoch = epoch_seconds(floor_to_day(hour))
    models = [f"batch-model-{index}" for index in range(10)]

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_bstream", "batch-stream@example.com"))
        logs = RequestLogsRepository(session)
        for index, model in enumerate(models):
            await _add_log(
                logs,
                account_id="acc_bstream",
                request_id=f"r_bs_{index}",
                requested_at=hour + timedelta(minutes=index + 1),
                cost_usd=1.0 + index,
                model=model,
            )
        # History behind the repriced hour keeps the repair's raw clamp at
        # `hour` (it never deletes buckets it cannot recompute from raw).
        await _add_log(
            logs,
            account_id="acc_bstream",
            request_id="r_bs_history",
            requested_at=floor_to_day(hour) - timedelta(hours=5),
            cost_usd=0.05,
        )
        await session.commit()

    time_rollup_module._upgrade_repair_done = True  # fold first, without any repair
    assert await run_hourly_fold_pass(now=now) >= 1
    assert await run_daily_fold_pass() >= 1

    # From here on, count the repair's whole-window aggregations: the
    # listener is registered only now so the seeding passes above (the
    # daily fold runs the same grouped statement) are not counted.
    # The fold runs on get_background_session(): once any earlier test ran the
    # app lifespan, init_background_db() has given it its own file engine, so
    # listen on whichever engine the fold actually uses.
    from app.db import session as db_session_module

    fold_engine = db_session_module._background_engine or db_session_module.engine
    event.listen(fold_engine.sync_engine, "before_cursor_execute", _capture_grouped)
    try:
        # Reprice half the models; delete one group's raw rows entirely so its
        # hourly rows vanish in the refold (subtract-only group); arm the marker.
        async with SessionLocal() as session:
            for index in range(5):
                await session.execute(
                    update(RequestLog).where(RequestLog.request_id == f"r_bs_{index}").values(cost_usd=100.0 + index)
                )
            await session.execute(delete(RequestLog).where(RequestLog.request_id == "r_bs_9"))
            await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=hour))
            await session.commit()

        for _ in range(5):
            _hourly_wm, _daily_wm, marker = await _fold_state_watermarks()
            if marker is None:
                break
            await run_hourly_fold_pass(now=now)
    finally:
        event.remove(fold_engine.sync_engine, "before_cursor_execute", _capture_grouped)
    hourly_wm_after, daily_wm_after, marker = await _fold_state_watermarks()
    assert marker is None
    assert hourly_wm_after is not None
    assert daily_wm_after == floor_to_day(hourly_wm_after)
    # Exactly one streamed whole-window aggregation per repair side (two
    # total, single chunk) — no OFFSET re-execution of the grouped query.
    assert len(grouped_statements) == 2, len(grouped_statements)

    mirrored = await _daily_rows_for_day(day_epoch)
    assert set(mirrored) == set(models)
    for index, model in enumerate(models):
        if index == 9:
            # Raw rows vanished: the subtract-only path zeroes the group.
            assert mirrored[model] == pytest.approx((0.0, 0, 0), abs=1e-9)
        elif index < 5:
            assert mirrored[model] == pytest.approx((100.0 + index, 1, 1), abs=1e-9)
        else:
            assert mirrored[model] == pytest.approx((1.0 + index, 1, 1), abs=1e-9)


@pytest.mark.asyncio
async def test_marker_cleared_between_unlocked_and_locked_read_does_not_refold_trailing_window(db_setup):
    """A marker that clears mid-check must not fall back to the 48h window.

    `run_hourly_fold_pass` re-checks `upgrade_repair_from` WITHOUT the state
    row lock so a migration can arm it against an already-running process.
    `_repair_next_upgrade_chunk` then re-reads it UNDER the lock. Between
    those two reads another leader can finish the repair and NULL the
    marker. The locked read then sees NULL, and if that path still fell back
    to `watermark - UPGRADE_REPAIR_WINDOW` it would DELETE and refold a full
    48h of the hourly, error and demand rollups on every later pass -
    unbounded recurring work triggered by an already-finished repair.

    Interleaving is forced deterministically: the unlocked probe reports a
    marker, then clears it before the locked read runs.
    """

    del db_setup
    now = utcnow()
    hour = floor_to_hour(now - timedelta(hours=30))

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_rc", "repair-race@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_rc", request_id="r_rc_old", requested_at=hour - timedelta(hours=5))
        await _add_log(logs, account_id="acc_rc", request_id="r_rc", requested_at=hour + timedelta(minutes=1))

    time_rollup_module._upgrade_repair_done = True
    assert await run_hourly_fold_pass(now=now) >= 1

    bucket = epoch_seconds(hour)
    before, _errors, _demand, _watermark = await _dump_all_rollups()
    baseline = {r.bucket_epoch: r.request_count for r in before}
    assert baseline[bucket] == 1

    # Marker is NULL: the repair has already completed. Simulate the racing
    # leader by reporting a marker on the unlocked probe only.
    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=None))
        await session.commit()

    probe_calls = 0
    original_probe = time_rollup_module._has_upgrade_repair_marker

    async def _marker_then_cleared() -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return True  # observed non-NULL; the racing leader clears it next

    # Count DELETEs issued against the three time-rollup tables. A refold is
    # value-idempotent, so comparing bucket contents cannot detect this defect;
    # the wasted delete+refold work IS the symptom.
    deletes = 0
    original_execute = AsyncSession.execute

    async def _counting_execute(self, statement, *args, **kwargs):
        nonlocal deletes
        if isinstance(statement, Delete):
            table = getattr(statement, "table", None)
            if getattr(table, "name", None) in (
                "request_usage_hourly_rollups",
                "request_usage_hourly_error_rollups",
                "request_demand_quarter_rollups",
            ):
                deletes += 1
        return await original_execute(self, statement, *args, **kwargs)

    time_rollup_module._has_upgrade_repair_marker = _marker_then_cleared
    AsyncSession.execute = _counting_execute
    try:
        await run_hourly_fold_pass(now=now)
    finally:
        AsyncSession.execute = original_execute
        time_rollup_module._has_upgrade_repair_marker = original_probe
        time_rollup_module._upgrade_repair_done = True

    assert probe_calls >= 1
    # Under the lock the marker was already NULL, so there is no marker range
    # to repair and the pass must delete no rollup bucket at all. The trailing
    # -window fallback would issue three DELETEs for a full 48h span.
    assert deletes == 0

    after, _errors, _demand, _watermark = await _dump_all_rollups()
    assert {r.bucket_epoch: r.request_count for r in after} == baseline


@pytest.mark.asyncio
async def test_incomplete_marker_repair_keeps_the_process_start_latch_set(db_setup):
    """Marker-driven repair must never reset the once-per-process latch.

    `_run_upgrade_repair` returns False whenever the suspect range needs more
    than `TS_MAX_SLICES_PER_PASS` chunks of `TS_FOLD_SLICE` (here: a marker
    range wider than 40 days). If a marker-driven pass assigned that False
    back to `_upgrade_repair_done`, the process-start latch would clear and
    the NEXT pass would take the unqualified `_run_upgrade_repair()` branch.
    Should another leader have cleared the marker by then, the locked read
    sees NULL and falls back to `watermark - UPGRADE_REPAIR_WINDOW`, deleting
    and refolding a full 48h of the hourly, error and demand rollups - the
    exact trailing-window refold the marker-only guard exists to prevent,
    reached through the latch instead of through the race.

    The invariant: only process-start repair owns the latch. Incomplete
    marker-driven work resumes from the persisted marker, never by re-arming
    the trailing-window defense.

    Both phases drive the real repair path against the real database; nothing
    stubs the chunk loop or its return value.
    """

    del db_setup
    now = utcnow()
    # Wider than TS_MAX_SLICES_PER_PASS x TS_FOLD_SLICE (20 x 48h = 960h), so
    # one pass provably cannot finish the range and returns False.
    oldest = floor_to_hour(now - timedelta(hours=1100))
    recent = floor_to_hour(now - timedelta(hours=30))

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_latch", "latch@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_latch", request_id="r_latch_old", requested_at=oldest)
        await _add_log(logs, account_id="acc_latch", request_id="r_latch_new", requested_at=recent)

    # Fold everything first, with the latch already set so no repair runs.
    time_rollup_module._upgrade_repair_done = True
    for _ in range(10):
        if await run_hourly_fold_pass(now=now) == 0:
            break
    _hourly, _errors, _demand, watermark = await _dump_all_rollups()
    assert watermark == _hourly_target(now)
    assert watermark - oldest > TS_MAX_SLICES_PER_PASS * TS_FOLD_SLICE

    baseline, _errors, _demand, _watermark = await _dump_all_rollups()
    baseline_counts = {r.bucket_epoch: r.request_count for r in baseline}

    # A migration arms the marker across the whole range against this
    # already-latched process.
    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=oldest))
        await session.commit()

    assert time_rollup_module._upgrade_repair_done is True
    await run_hourly_fold_pass(now=now)

    # Phase 1: the pass could not finish the range, so it persisted partial
    # progress in the marker - and left the process-start latch alone.
    async with SessionLocal() as session:
        marker = (
            await session.execute(
                select(AccountUsageRollupState.upgrade_repair_from).where(AccountUsageRollupState.id == 1)
            )
        ).scalar_one()
    assert marker is not None, "incomplete repair must persist its resume point"
    assert marker > oldest, "the repair must have advanced through chunks"
    assert marker < watermark, "the range must genuinely be unfinished"
    assert time_rollup_module._upgrade_repair_done is True, (
        "marker-driven repair must not reset the once-per-process latch"
    )

    # Phase 2: another leader finishes the repair and NULLs the marker before
    # the next pass. With the latch intact this pass must do nothing at all.
    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=None))
        await session.commit()

    deletes = 0
    original_execute = AsyncSession.execute

    async def _counting_execute(self, statement, *args, **kwargs):
        nonlocal deletes
        if isinstance(statement, Delete):
            table = getattr(statement, "table", None)
            if getattr(table, "name", None) in (
                "request_usage_hourly_rollups",
                "request_usage_hourly_error_rollups",
                "request_demand_quarter_rollups",
            ):
                deletes += 1
        return await original_execute(self, statement, *args, **kwargs)

    AsyncSession.execute = _counting_execute
    try:
        await run_hourly_fold_pass(now=now)
    finally:
        AsyncSession.execute = original_execute
        time_rollup_module._upgrade_repair_done = True

    # A cleared latch would take the unqualified branch and refold the
    # trailing 48h window across all three tables.
    assert deletes == 0

    after, _errors, _demand, after_watermark = await _dump_all_rollups()
    assert {r.bucket_epoch: r.request_count for r in after} == baseline_counts
    assert after_watermark == watermark


@pytest.mark.asyncio
async def test_incomplete_marker_repair_resumes_from_the_persisted_marker(db_setup):
    """Keeping the latch set must not strand an unfinished marker repair.

    Companion to the latch-ownership test: with the marker still non-NULL the
    unlocked probe re-triggers marker-only repair on every later pass, so a
    range too wide for one pass converges across passes and clears itself -
    resumption rides the persisted marker, not the latch.
    """

    del db_setup
    now = utcnow()
    oldest = floor_to_hour(now - timedelta(hours=1100))
    recent = floor_to_hour(now - timedelta(hours=30))

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_resume", "resume@example.com"))
        logs = RequestLogsRepository(session)
        await _add_log(logs, account_id="acc_resume", request_id="r_resume_old", requested_at=oldest)
        await _add_log(logs, account_id="acc_resume", request_id="r_resume_new", requested_at=recent)

    time_rollup_module._upgrade_repair_done = True
    for _ in range(10):
        if await run_hourly_fold_pass(now=now) == 0:
            break

    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).values(upgrade_repair_from=oldest))
        await session.commit()

    markers: list[datetime | None] = []
    for _ in range(5):
        await run_hourly_fold_pass(now=now)
        async with SessionLocal() as session:
            markers.append(
                (
                    await session.execute(
                        select(AccountUsageRollupState.upgrade_repair_from).where(AccountUsageRollupState.id == 1)
                    )
                ).scalar_one()
            )
        assert time_rollup_module._upgrade_repair_done is True
        if markers[-1] is None:
            break

    assert markers[-1] is None, f"marker repair never converged: {markers}"
    assert len(markers) > 1, "this range must need more than one pass to be a resumption test"
    # Strictly monotonic progress while unfinished.
    advanced = [m for m in markers if m is not None]
    assert advanced == sorted(advanced) and len(set(advanced)) == len(advanced)


# ---------------------------------------------------------------------------
# Daily fold pass: the hourly rollups folded into the daily lifetime store.
# ---------------------------------------------------------------------------

_DAY1 = _HOUR - (_HOUR % DAILY_BUCKET_SECONDS)  # 2025-07-23T00:00:00Z


def _daily_row(*, day_epoch: int = _DAY1, **kwargs) -> DailyUsageRollupRow:
    values: dict[str, Any] = dict(
        account_id="acc_a",
        api_key_id=_S,
        model="gpt-5.1-codex",
        service_tier=_S,
        request_kind="normal",
        is_deleted=False,
    )
    values.update(kwargs)
    values.setdefault("usage_account", _default_usage_account(values["account_id"]))
    return DailyUsageRollupRow(day_epoch=day_epoch, **values)


async def _dump_daily() -> tuple[list[DailyUsageRollupRow], datetime | None]:
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        rows, watermark = await repo.read_daily()

    def _sort_key(r: DailyUsageRollupRow) -> tuple:
        return (r.day_epoch, r.account_id, r.api_key_id, r.model, r.service_tier, r.request_kind, r.is_deleted)

    return sorted(rows, key=_sort_key), watermark


async def _set_watermarks(**values: datetime) -> None:
    async with SessionLocal() as session:
        await session.execute(update(AccountUsageRollupState).where(AccountUsageRollupState.id == 1).values(**values))
        await session.commit()


@pytest.mark.asyncio
async def test_daily_fold_folds_hourly_dimensions_and_measures(db_setup):
    """Two same-day hourly rows collapse into one daily row per dimension
    set; the watermark lands on floor_day(hourly watermark) and a second
    pass is a no-op (idempotent)."""
    await _bootstrap_state()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly(
            [
                # Day 1, same dimensions across two hours: fold to one row.
                _hourly_row(
                    _DAY1 + 20 * HOURLY_BUCKET_SECONDS,
                    request_count=2,
                    input_tokens=10,
                    output_tokens=6,
                    reasoning_tokens=2,
                    output_or_reasoning_tokens=6,
                    cached_input_tokens=3,
                    cached_input_tokens_clamped=2,
                    cost_usd=0.1,
                    cost_count=1,
                ),
                _hourly_row(
                    _DAY1 + 21 * HOURLY_BUCKET_SECONDS,
                    request_count=3,
                    input_tokens=15,
                    output_tokens=9,
                    reasoning_tokens=3,
                    output_or_reasoning_tokens=9,
                    cached_input_tokens=4,
                    cached_input_tokens_clamped=4,
                    cost_usd=0.2,
                    cost_count=1,
                ),
                # Day 2, distinct model dimension: its own daily row.
                _hourly_row(
                    _DAY1 + DAILY_BUCKET_SECONDS + HOURLY_BUCKET_SECONDS,
                    model="gpt-5.1-mini",
                    request_count=4,
                    error_count=1,
                    cancelled_count=2,
                    input_tokens=7,
                    cost_usd=0.05,
                    cost_count=1,
                ),
                # Day 2, warmup kind: folded verbatim as a dimension.
                _hourly_row(
                    _DAY1 + DAILY_BUCKET_SECONDS + 2 * HOURLY_BUCKET_SECONDS,
                    request_kind="limit_warmup",
                    request_count=1,
                    input_tokens=1,
                    cost_usd=0.0,
                ),
            ]
        )
        await session.commit()
    hourly_watermark = _DAY1 + 2 * DAILY_BUCKET_SECONDS
    await _set_watermarks(hourly_folded_through=epoch_to_datetime(hourly_watermark))

    committed = await run_daily_fold_pass()
    assert committed == 1

    daily, watermark = await _dump_daily()
    assert watermark == epoch_to_datetime(hourly_watermark)
    assert [(r.day_epoch, r.account_id, r.model, r.request_kind) for r in daily] == [
        (_DAY1, "acc_a", "gpt-5.1-codex", "normal"),
        (_DAY1 + DAILY_BUCKET_SECONDS, "acc_a", "gpt-5.1-codex", "limit_warmup"),
        (_DAY1 + DAILY_BUCKET_SECONDS, "acc_a", "gpt-5.1-mini", "normal"),
    ]
    day1 = daily[0]
    assert day1.request_count == 5
    assert day1.input_tokens == 25
    assert day1.output_tokens == 15
    assert day1.reasoning_tokens == 5
    assert day1.output_or_reasoning_tokens == 15
    assert day1.cached_input_tokens == 7
    assert day1.cached_input_tokens_clamped == 6
    assert day1.cost_usd == pytest.approx(0.3)
    assert day1.cost_count == 2
    day2_warmup = daily[1]
    assert day2_warmup.request_count == 1 and day2_warmup.input_tokens == 1
    day2_mini = daily[2]
    assert (day2_mini.request_count, day2_mini.error_count, day2_mini.cancelled_count) == (4, 1, 2)
    assert day2_mini.cost_usd == pytest.approx(0.05)

    # Idempotent: the watermark equals the target, the next pass writes nothing.
    assert await run_daily_fold_pass() == 0
    assert (await _dump_daily())[0] == daily


@pytest.mark.asyncio
async def test_daily_fold_refold_after_watermark_reset_converges(db_setup):
    """The escape-hatch reset (operator rewinds the daily watermark while
    daily rows survive) must converge on the same rows — the defensive
    DELETE makes a re-fold replace, never double-count."""
    await _bootstrap_state()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly(
            [
                _hourly_row(
                    _DAY1 + HOURLY_BUCKET_SECONDS,
                    request_count=2,
                    input_tokens=10,
                    cost_usd=0.1,
                    cost_count=1,
                )
            ]
        )
        await session.commit()
    hourly_watermark = _DAY1 + DAILY_BUCKET_SECONDS
    await _set_watermarks(hourly_folded_through=epoch_to_datetime(hourly_watermark))
    assert await run_daily_fold_pass() == 1
    before = (await _dump_daily())[0]

    # Reset only the daily watermark (rows deliberately kept).
    await _set_watermarks(daily_folded_through=_EPOCH)
    assert await run_daily_fold_pass() == 1
    after, watermark = await _dump_daily()
    assert watermark == epoch_to_datetime(hourly_watermark)
    assert after == before
    assert all(r.request_count == 2 for r in after)


@pytest.mark.asyncio
async def test_daily_fold_backfill_progresses_across_capped_passes(db_setup, monkeypatch):
    """The initial backfill folds at most TS_MAX_SLICES_PER_PASS
    DAILY_FOLD_SLICE slices per pass; each pass commits its watermark
    advance so progress accumulates across passes until the target."""
    await _bootstrap_state()
    monkeypatch.setattr(time_rollup_module, "TS_MAX_SLICES_PER_PASS", 1)
    days = 70
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly(
            [
                _hourly_row(
                    _DAY1 + day * DAILY_BUCKET_SECONDS + HOURLY_BUCKET_SECONDS,
                    request_count=1,
                    input_tokens=2,
                )
                for day in range(days)
            ]
        )
        await session.commit()
    hourly_watermark = _DAY1 + days * DAILY_BUCKET_SECONDS
    await _set_watermarks(hourly_folded_through=epoch_to_datetime(hourly_watermark))

    slice_seconds = int(time_rollup_module.DAILY_FOLD_SLICE.total_seconds())
    assert slice_seconds == DAILY_BUCKET_SECONDS * 30
    assert await run_daily_fold_pass() == 1
    _, watermark = await _dump_daily()
    assert watermark == epoch_to_datetime(_DAY1 + 30 * DAILY_BUCKET_SECONDS)

    assert await run_daily_fold_pass() == 1
    assert (await _dump_daily())[1] == epoch_to_datetime(_DAY1 + 60 * DAILY_BUCKET_SECONDS)

    assert await run_daily_fold_pass() == 1
    daily, watermark = await _dump_daily()
    assert watermark == epoch_to_datetime(hourly_watermark)
    assert len(daily) == days
    assert sum(r.request_count for r in daily) == days
    assert await run_daily_fold_pass() == 0


@pytest.mark.asyncio
async def test_daily_fold_empty_history_advances_watermark(db_setup):
    """No hourly rows below the target: the pass still advances the daily
    watermark (keeping readers' rolled-window bounds current) and writes
    nothing."""
    await _bootstrap_state()
    hourly_watermark = _DAY1 + 5 * DAILY_BUCKET_SECONDS
    await _set_watermarks(hourly_folded_through=epoch_to_datetime(hourly_watermark))

    assert await run_daily_fold_pass() == 1
    daily, watermark = await _dump_daily()
    assert daily == []
    assert watermark == epoch_to_datetime(hourly_watermark)
    assert await run_daily_fold_pass() == 0


@pytest.mark.asyncio
async def test_daily_fold_waits_for_hourly_coverage(db_setup):
    """The daily target is floor_day(hourly watermark): hours the hourly
    fold has not covered yet must never leak into the daily store."""
    await _bootstrap_state()
    async with SessionLocal() as session:
        repo = RequestUsageTimeRollupRepository(session)
        await repo.add_hourly([_hourly_row(_DAY1 + HOURLY_BUCKET_SECONDS, request_count=1, input_tokens=2)])
        await session.commit()
    # Hourly watermark mid-day: only the PREVIOUS whole day is foldable.
    hourly_watermark = _DAY1 + DAILY_BUCKET_SECONDS + 3 * HOURLY_BUCKET_SECONDS
    await _set_watermarks(hourly_folded_through=epoch_to_datetime(hourly_watermark))

    assert await run_daily_fold_pass() == 1
    daily, watermark = await _dump_daily()
    assert watermark == epoch_to_datetime(_DAY1 + DAILY_BUCKET_SECONDS)
    assert [r.day_epoch for r in daily] == [_DAY1]


@pytest.mark.asyncio
async def test_account_soft_delete_mirrors_daily_rollups(db_setup):
    """The lifecycle mirror rekeys the daily lifetime store exactly like the
    hourly table (same dimensions) — the reports lifetime reads depend on
    it."""
    now = utcnow()
    await _seed_account_history("acc_daily_mirror", "daily-mirror@example.com", now)
    await run_hourly_fold_pass(now=now)
    assert await run_daily_fold_pass() == 1
    daily_before, _ = await _dump_daily()
    assert daily_before
    assert all(r.account_id == "acc_daily_mirror" and not r.is_deleted for r in daily_before)
    total_before = sum(r.request_count for r in daily_before)

    async with SessionLocal() as session:
        assert await AccountsRepository(session).delete("acc_daily_mirror")

    daily, _ = await _dump_daily()
    assert sum(r.request_count for r in daily) == total_before
    assert all(r.account_id == _S and r.is_deleted for r in daily)


@pytest.mark.asyncio
async def test_conversation_labeled_day_counts_fast_path_matches_union(db_setup):
    """The flat per-day conversation fast path must exactly match grouping
    the labeled presence union for the window shapes it accepts (whole-hour
    offsets, contiguous exact-24h hour-grid-aligned windows), and must
    decline (None) the shapes it cannot serve so callers keep the union
    fallback."""
    now = utcnow()
    hour = floor_to_hour(now - timedelta(days=2))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("acc_cfast", "cfast-ts@example.com"))
        logs = RequestLogsRepository(session)
        for index, (offset, conversation_id) in enumerate(
            [
                (timedelta(minutes=1), "conv_fast_a"),
                (timedelta(minutes=2), "conv_fast_a"),
                (timedelta(hours=12, minutes=1), "conv_fast_b"),
                (timedelta(hours=23, minutes=59), "conv_fast_c"),
            ]
        ):
            await _add_log(
                logs,
                account_id="acc_cfast",
                request_id=f"r_cfast_{index}",
                requested_at=hour + offset,
                conversation_id=conversation_id,
            )
    await run_conversation_fold_pass(now=now)
    # A live-tail row inserted after the fold at the current whole hour is
    # at or above the conversation watermark (raw complement arm), so the
    # seeded state stays consistent with the watermark contract.
    late_at = floor_to_hour(now)
    async with SessionLocal() as session:
        await _add_log(
            RequestLogsRepository(session),
            account_id="acc_cfast",
            request_id="r_cfast_late",
            requested_at=late_at,
            conversation_id="conv_fast_a",
        )

    seeded = [
        (hour + timedelta(minutes=1), "conv_fast_a"),
        (hour + timedelta(minutes=2), "conv_fast_a"),
        (hour + timedelta(hours=12, minutes=1), "conv_fast_b"),
        (hour + timedelta(hours=23, minutes=59), "conv_fast_c"),
        (late_at, "conv_fast_a"),
    ]
    # One extra day covers offsets that shift the tail row's local date.
    start_date = hour.date()
    end_date = (now + timedelta(days=1)).date()

    async def _counts(tz: timezone) -> tuple[dict[str, int], bool]:
        windows = _daily_bucket_ranges(start_date, end_date, tz)
        offset = int(tz.utcoffset(None).total_seconds())
        async with SessionLocal() as session:
            stmt = conversation_labeled_day_counts_stmt(session, windows, offset_seconds=offset)
            assert stmt is not None, tz
            fast = {
                datetime.fromtimestamp(int(day_index) * 86400, tz=timezone.utc).date().isoformat(): int(count)
                for day_index, count in (await session.execute(stmt)).all()
            }
            union = conversation_labeled_presence_union(session, windows).subquery()
            slow = {
                label_date: int(count)
                for label_date, count in (
                    await session.execute(
                        select(union.c.label, func.count(func.distinct(union.c.cid))).group_by(union.c.label)
                    )
                ).all()
            }
        expected: dict[str, set[str]] = {}
        for requested_at, conversation_id in seeded:
            epoch = int(requested_at.replace(tzinfo=timezone.utc).timestamp())
            day = datetime.fromtimestamp((epoch + offset) // 86400 * 86400, tz=timezone.utc).date().isoformat()
            expected.setdefault(day, set()).add(conversation_id)
        return fast, fast == slow == {day: len(cids) for day, cids in expected.items()}

    for tz in (timezone.utc, timezone(timedelta(hours=2))):
        _, matches = await _counts(tz)
        assert matches, tz

    # Declined shapes: non-whole-hour offset, and non-contiguous windows.
    windows = _daily_bucket_ranges(start_date, end_date, timezone.utc)
    async with SessionLocal() as session:
        assert conversation_labeled_day_counts_stmt(session, windows, offset_seconds=5 * 3600 + 1800) is None
        assert conversation_labeled_day_counts_stmt(session, windows[1:], offset_seconds=0) is not None
        assert conversation_labeled_day_counts_stmt(session, [windows[0], windows[2]], offset_seconds=0) is None
