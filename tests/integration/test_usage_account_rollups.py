"""Usage-account dimension of the hourly/daily usage rollups.

Every request is charged to one usage account (Codex account, CLIProxyAPI
sign-in, sidecar source, or unattributed); the fold stores it, the backfill
attributes rows folded before the dimension existed without changing totals,
and the reports list every usage account as its own row.
"""

from __future__ import annotations

from dataclasses import astuple, replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    AccountUsageRollupState,
    ClaudeSidecarUsageEvent,
    RequestLog,
    RequestUsageDailyRollup,
    RequestUsageHourlyRollup,
)
from app.db.session import SessionLocal
from app.modules.accounts.usage_account_backfill import (
    normalize_sidecar_model,
    run_usage_account_backfill_pass,
)
from app.modules.accounts.usage_accounts import (
    describe_usage_account,
    lifetime_totals_by_usage_account,
    monthly_by_usage_account,
)
from app.modules.accounts.usage_rollup import USAGE_ACCOUNT_BACKFILL_COMPLETE
from app.modules.accounts.usage_time_rollup import (
    _HOURLY_KEY_COLUMNS,
    _HOURLY_MEASURE_COLUMNS,
    DAILY_BUCKET_SECONDS,
    DIMENSION_SENTINEL,
    USAGE_ACCOUNT_PENDING,
    USAGE_ACCOUNT_UNATTRIBUTED,
    DailyUsageRollupRow,
    HourlyUsageRollupRow,
    RequestUsageTimeRollupRepository,
    epoch_seconds,
    floor_to_day,
    floor_to_hour,
    is_codex_usage_account,
    mirror_account_soft_delete_into_time_rollups,
    run_daily_fold_pass,
    run_hourly_fold_pass,
    usage_account_expr,
    usage_account_identity,
)
from app.modules.claude_sidecar.quota import SidecarAuthQuota, SidecarQuotaSnapshot, snapshot_to_json
from app.modules.request_logs.cost_backfill import backfill_missing_costs
from app.modules.settings.repository import SettingsRepository
from tests.snapshot_helpers import prepare_read_snapshot

pytestmark = pytest.mark.integration

_S = DIMENSION_SENTINEL
_CLAUDE_A = "sidecar:claude:aaaa1111bbbb2222"
_CLAUDE_B = "sidecar:claude:cccc3333dddd4444"
_XAI = "sidecar:xai:eeee5555ffff6666"


# --- identity ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("account_id", "source", "provider", "auth_index", "expected"),
    [
        ("acc_1", "claude_sidecar", "claude", "aaaa", "acc_1"),
        (None, "claude_sidecar", "claude", "aaaa1111bbbb2222", _CLAUDE_A),
        (None, "claude_sidecar", "xai", "eeee5555ffff6666", _XAI),
        (None, "claude_sidecar", None, "abcd", "sidecar:unknown:abcd"),
        (None, "claude_sidecar", None, None, "source:claude_sidecar"),
        (None, "claude_sidecar", "claude", "", "source:claude_sidecar"),
        (None, "openrouter_sidecar", None, None, "source:openrouter_sidecar"),
        (None, "openai_compat:ep-1", None, None, "source:openai_compat:ep-1"),
        (None, None, None, None, USAGE_ACCOUNT_UNATTRIBUTED),
        (None, "", None, None, USAGE_ACCOUNT_UNATTRIBUTED),
    ],
)
def test_usage_account_identity(account_id, source, provider, auth_index, expected):
    assert usage_account_identity(account_id, source, provider, auth_index) == expected


@pytest.mark.parametrize(
    ("identity", "codex"),
    [("acc_1", True), (_CLAUDE_A, False), ("source:openrouter_sidecar", False), ("unattributed", False), ("", False)],
)
def test_is_codex_usage_account(identity, codex):
    assert is_codex_usage_account(identity) is codex


async def test_usage_account_expr_matches_python_identity(db_setup):
    """The SQL mirror derives the same identity as the Python function for
    every attribution shape."""
    cases = [
        ("acc_x", "claude_sidecar", "claude", "aaaa"),
        (None, "claude_sidecar", "claude", "aaaa1111bbbb2222"),
        (None, "claude_sidecar", None, "abcd"),
        (None, "claude_sidecar", None, None),
        (None, "claude_sidecar", "claude", ""),
        (None, "openai_compat:ep-1", None, None),
        (None, None, None, None),
        (None, "", None, None),
    ]
    async with SessionLocal() as session:
        if True:
            await _seed_account(session, "acc_x")
        for index, (account_id, source, provider, auth_index) in enumerate(cases):
            session.add(
                _log(
                    f"expr-{index}",
                    utcnow(),
                    account_id=account_id,
                    source=source,
                    sidecar_provider=provider,
                    sidecar_auth_index=auth_index,
                )
            )
        await session.commit()
        rows = (
            await session.execute(select(RequestLog.request_id, usage_account_expr()).order_by(RequestLog.id))
        ).all()
    assert [identity for _, identity in rows] == [usage_account_identity(*case) for case in cases]


def test_describe_usage_account_names():
    assert describe_usage_account(_CLAUDE_A, sidecar_names={_CLAUDE_A: "me@example.com"}).name == (
        "me@example.com (Claude)"
    )
    assert describe_usage_account(_XAI).name == "xAI sign-in eeee5555"
    assert describe_usage_account("source:openrouter_sidecar").name == "OpenRouter"
    assert describe_usage_account("source:openai_compat:ep", source_names={"openai_compat:ep": "Local"}).name == "Local"
    assert describe_usage_account("acc_1", account_names={"acc_1": "alias"}).name == "alias"
    unattributed = describe_usage_account(USAGE_ACCOUNT_UNATTRIBUTED)
    assert (unattributed.kind, unattributed.name) == ("unattributed", "Unattributed")


def test_normalize_sidecar_model():
    assert normalize_sidecar_model("cc/claude-opus-5[1m]") == "claude-opus-5"
    assert normalize_sidecar_model("cp-claude-opus-4-8") == "claude-opus-4-8"
    assert normalize_sidecar_model("Claude-Opus-5") == "claude-opus-5"


# --- fold ----------------------------------------------------------------------


async def test_hourly_and_daily_folds_split_by_usage_account(db_setup):
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        await _seed_account(session, "acc_f")
        session.add_all(
            [
                _log("c1", hour + timedelta(minutes=1), account_id="acc_f", cost=0.5),
                _log("s1", hour + timedelta(minutes=2), **_claude_a(), cost=1.0),
                _log("s2", hour + timedelta(minutes=3), **_claude_a(), cost=2.0),
                _log("s3", hour + timedelta(minutes=4), **_claude_b(), cost=4.0),
                _log("s4", hour + timedelta(minutes=5), source="claude_sidecar", cost=8.0),
                _log("o1", hour + timedelta(minutes=6), source="openrouter_sidecar", cost=16.0),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()

    expected = {
        "acc_f": (1, 0.5),
        _CLAUDE_A: (2, 3.0),
        _CLAUDE_B: (1, 4.0),
        "source:claude_sidecar": (1, 8.0),
        "source:openrouter_sidecar": (1, 16.0),
    }
    for table in (RequestUsageHourlyRollup, RequestUsageDailyRollup):
        assert await _by_usage_account(table) == expected
    async with SessionLocal() as session:
        null_rows = (
            await session.execute(
                select(func.count())
                .where(RequestUsageHourlyRollup.account_id == _S)
                .select_from(RequestUsageHourlyRollup)
            )
        ).scalar_one()
    # The account_id dimension is unchanged: sidecar rows keep the sentinel.
    assert null_rows == 4


async def test_fresh_store_needs_no_backfill(db_setup):
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add(_log("s1", hour, **_claude_a()))
        await session.commit()
    await run_hourly_fold_pass()
    async with SessionLocal() as session:
        state = await session.get(AccountUsageRollupState, 1)
        assert state is not None
        assert state.usage_account_backfilled_through == USAGE_ACCOUNT_BACKFILL_COMPLETE
    assert await run_usage_account_backfill_pass() == 0


# --- backfill --------------------------------------------------------------------


async def test_backfill_rederives_raw_window_and_preserves_totals(db_setup):
    """Rows folded before the dimension existed (pending '') are split from
    raw by identity; totals across identities stay exactly the same."""
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        await _seed_account(session, "acc_b")
        session.add_all(
            [
                _log("c1", hour + timedelta(minutes=1), account_id="acc_b", cost=0.25),
                _log("s1", hour + timedelta(minutes=2), **_claude_a(), cost=1.5, cached=10),
                _log("s2", hour + timedelta(minutes=3), **_claude_b(), cost=2.25, status="error"),
                _log("s3", hour + timedelta(minutes=4), source="orcarouter_sidecar", cost=0.125),
                _log("x1", hour + timedelta(minutes=5), **_xai(), cost=0.0625, deleted=True),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    before_hourly = await _grand_totals(RequestUsageHourlyRollup)
    before_daily = await _grand_totals(RequestUsageDailyRollup)
    await _make_pending()

    await _run_backfill()

    assert await _pending_count() == 0
    assert await _grand_totals(RequestUsageHourlyRollup) == before_hourly
    assert await _grand_totals(RequestUsageDailyRollup) == before_daily
    expected = {
        "acc_b": (1, 0.25),
        _CLAUDE_A: (1, 1.5),
        _CLAUDE_B: (1, 2.25),
        "source:orcarouter_sidecar": (1, 0.125),
        _XAI: (1, 0.0625),
    }
    assert await _by_usage_account(RequestUsageHourlyRollup) == expected
    assert await _by_usage_account(RequestUsageDailyRollup) == expected
    # Re-running is a no-op: nothing is pending, nothing is counted twice.
    await _reset_backfill_watermark()
    await _run_backfill()
    assert await _by_usage_account(RequestUsageHourlyRollup) == expected
    assert await _by_usage_account(RequestUsageDailyRollup) == expected


async def test_backfill_keeps_mismatched_raw_group_whole_as_unattributed(db_setup):
    """When the retained raw rows no longer sum to the folded row (history
    the fold saw is gone), the row moves whole to unattributed - never split
    on partial evidence, never dropped."""
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add_all(
            [
                _log("s1", hour + timedelta(minutes=2), **_claude_a(), cost=1.0),
                _log("s2", hour + timedelta(minutes=3), **_claude_b(), cost=2.0),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    await _make_pending()
    async with SessionLocal() as session:
        # A raw row vanishes (the fold already counted it).
        await session.execute(RequestLog.__table__.delete().where(RequestLog.request_id == "s2"))
        await session.commit()

    await _run_backfill()

    assert await _by_usage_account(RequestUsageHourlyRollup) == {USAGE_ACCOUNT_UNATTRIBUTED: (2, 3.0)}
    assert await _by_usage_account(RequestUsageDailyRollup) == {USAGE_ACCOUNT_UNATTRIBUTED: (2, 3.0)}


async def test_backfill_attributes_pre_raw_history_through_usage_events(db_setup):
    """Rollup rows older than the retained raw logs are attributed through
    CLIProxyAPI's usage events, only when one sign-in served exactly every
    request of that model on that day; mixed or uncovered groups stay
    unattributed. Codex rows keep their account."""
    day = floor_to_day(utcnow() - timedelta(days=200))
    h = epoch_seconds(day)
    rows = [
        # One sign-in served all 3 requests of this model on this day.
        _hourly(h, "cc/claude-opus-5", requests=2, cost=2.0),
        _hourly(h + 3600, "cc/claude-opus-5[1m]", requests=1, cost=1.0),
        # Two sign-ins served this model: ambiguous at day grain; the hour
        # grain is unambiguous for the first hour only.
        _hourly(h, "cc/claude-fable-5", requests=1, cost=4.0),
        _hourly(h + 7200, "cc/claude-fable-5", requests=1, cost=8.0),
        # Event count differs from the rollup count: not attributed.
        _hourly(h, "cc/claude-sonnet-5", requests=5, cost=16.0),
        # Soft-deleted history is never attributed through events.
        _hourly(h, "cc/claude-opus-5", requests=1, cost=32.0, is_deleted=True),
        # A Codex row keeps its account.
        _hourly(h, "gpt-5.5", requests=4, cost=64.0, account_id="acc_old"),
    ]
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(rows)
        await RequestUsageTimeRollupRepository(session).add_daily(_daily_from(rows))
        session.add_all(
            [
                *_events(day + timedelta(minutes=5), "aaaa1111bbbb2222", "claude-opus-5", 3),
                *_events(day + timedelta(minutes=6), "aaaa1111bbbb2222", "claude-fable-5", 1),
                *_events(day + timedelta(hours=2, minutes=1), "cccc3333dddd4444", "claude-fable-5", 1),
                *_events(day + timedelta(minutes=7), "aaaa1111bbbb2222", "claude-sonnet-5", 4),
            ]
        )
        # Retained raw starts after this history.
        session.add(_log("recent", utcnow() - timedelta(days=1), account_id=None, source="claude_sidecar"))
        await session.commit()
    await _set_state(hourly=floor_to_hour(utcnow() - timedelta(hours=3)), daily=floor_to_day(utcnow()))
    before_hourly = await _grand_totals(RequestUsageHourlyRollup)
    before_daily = await _grand_totals(RequestUsageDailyRollup)

    await _run_backfill()

    assert await _grand_totals(RequestUsageHourlyRollup) == before_hourly
    assert await _grand_totals(RequestUsageDailyRollup) == before_daily
    assert await _by_usage_account(RequestUsageHourlyRollup) == {
        _CLAUDE_A: (4, 7.0),
        _CLAUDE_B: (1, 8.0),
        "acc_old": (4, 64.0),
        USAGE_ACCOUNT_UNATTRIBUTED: (6, 48.0),
    }
    # Daily rows split the way their hourly source rows did.
    assert await _by_usage_account(RequestUsageDailyRollup) == await _by_usage_account(RequestUsageHourlyRollup)


async def test_backfill_daily_rows_without_hourly_source_use_day_events(db_setup):
    """A daily row whose hourly rows were pruned is attributed at day grain
    through the usage events, or kept whole."""
    day = floor_to_day(utcnow() - timedelta(days=400))
    d = epoch_seconds(day)
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_daily(
            [
                _daily(d, "cc/claude-opus-5", requests=2, cost=3.0),
                _daily(d, "z-ai/glm-5.3", requests=1, cost=0.5),
            ]
        )
        session.add_all(_events(day + timedelta(hours=1), "aaaa1111bbbb2222", "claude-opus-5", 2))
        await session.commit()
    await _set_state(hourly=floor_to_hour(utcnow() - timedelta(hours=3)), daily=floor_to_day(utcnow()))

    await _run_backfill()

    assert await _by_usage_account(RequestUsageDailyRollup) == {
        _CLAUDE_A: (2, 3.0),
        USAGE_ACCOUNT_UNATTRIBUTED: (1, 0.5),
    }


async def test_backfill_merges_into_rows_a_mirror_already_rekeyed(db_setup):
    """A pending row whose target identity already has a row (for example a
    lifecycle mirror merged one in) is merge-added, not duplicated."""
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    h = epoch_seconds(hour)
    async with SessionLocal() as session:
        await _seed_account(session, "acc_m")
        session.add(_log("c1", hour + timedelta(minutes=1), account_id="acc_m", cost=1.0))
        await session.commit()
    await run_hourly_fold_pass()
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(
            [_hourly(h, "gpt-5.1-codex", requests=2, cost=5.0, account_id="acc_m", usage_account=USAGE_ACCOUNT_PENDING)]
        )
        await session.commit()
    await _reset_backfill_watermark()
    await _run_backfill()
    assert await _by_usage_account(RequestUsageHourlyRollup) == {"acc_m": (3, 6.0)}
    assert await _pending_count() == 0


async def test_soft_delete_mirror_keeps_usage_account_consistent(db_setup):
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        await _seed_account(session, "acc_d")
        session.add(_log("c1", hour + timedelta(minutes=1), account_id="acc_d", cost=1.0))
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    async with SessionLocal() as session:
        await mirror_account_soft_delete_into_time_rollups(session, "acc_d")
        await session.commit()
    for table in (RequestUsageHourlyRollup, RequestUsageDailyRollup):
        assert await _by_usage_account(table) == {USAGE_ACCOUNT_UNATTRIBUTED: (1, 1.0)}


async def test_cost_backfill_mirrors_into_the_identity_row(db_setup):
    """The missing-cost repair adds the cost to the one hourly row that
    folded the request (its identity), never to a sibling identity."""
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add_all(
            [
                _log("s1", hour + timedelta(minutes=1), **_claude_a(), cost=None, model="gpt-5.1"),
                _log("s2", hour + timedelta(minutes=2), **_claude_b(), cost=1.0, model="gpt-5.1"),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    async with SessionLocal() as session:
        batch = await backfill_missing_costs(session)
    assert batch.updated == 1
    async with SessionLocal() as session:
        repaired = (
            await session.execute(select(RequestLog.cost_usd).where(RequestLog.request_id == "s1"))
        ).scalar_one()
    totals = await _by_usage_account(RequestUsageHourlyRollup)
    assert totals[_CLAUDE_B] == (1, 1.0)
    assert totals[_CLAUDE_A] == (1, pytest.approx(repaired))


# --- reads -----------------------------------------------------------------------


async def test_lifetime_and_monthly_reads_cover_sidecar_sign_ins(db_setup):
    """Lifetime totals and the by-month view list every sign-in, and their
    sum equals the grand total of all traffic."""
    now = utcnow()
    old = floor_to_hour(now - timedelta(days=40))
    recent = now - timedelta(minutes=10)  # live raw tail
    async with SessionLocal() as session:
        await _seed_account(session, "acc_r")
        session.add_all(
            [
                _log("c1", old, account_id="acc_r", cost=1.0),
                _log("s1", old + timedelta(minutes=1), **_claude_a(), cost=2.0, cached=7),
                _log("s2", recent, **_claude_a(), cost=4.0, status="error"),
                _log("x1", recent, **_xai(), cost=8.0),
                _log("d1", old, account_id=None, cost=16.0, deleted=True, source="openrouter_sidecar"),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    async with SessionLocal() as session:
        lifetime = await lifetime_totals_by_usage_account(session)
        with_deleted = await lifetime_totals_by_usage_account(session, exclude_deleted=False)
        months = await monthly_by_usage_account(session)
    assert {key: (row.requests, row.cost_usd) for key, row in lifetime.items()} == {
        "acc_r": (1, 1.0),
        _CLAUDE_A: (2, 6.0),
        _XAI: (1, 8.0),
    }
    assert lifetime[_CLAUDE_A].errors == 1
    assert lifetime[_CLAUDE_A].cached_input_tokens == 7
    assert with_deleted["source:openrouter_sidecar"].cost_usd == 16.0
    assert sum(row.cost_usd for row in months) == pytest.approx(31.0)
    by_month = {(row.usage_account, row.month): row.requests for row in months}
    assert by_month[(_CLAUDE_A, old.strftime("%Y-%m"))] == 1
    assert by_month[(_CLAUDE_A, recent.strftime("%Y-%m"))] == 1


async def test_reports_api_lists_each_sidecar_sign_in(async_client, db_setup):
    now = utcnow()
    day = floor_to_hour(now - timedelta(days=5))
    async with SessionLocal() as session:
        await _seed_account(session, "acc_api")
        session.add_all(
            [
                _log("c1", day, account_id="acc_api", cost=1.0),
                _log("s1", day + timedelta(minutes=1), **_claude_a(), cost=2.0),
                _log("s2", day + timedelta(minutes=2), **_claude_b(), cost=3.0),
                _log("o1", day + timedelta(minutes=3), source="openrouter_sidecar", cost=0.5),
            ]
        )
        await session.commit()
    await _set_sidecar_snapshot([("aaaa1111bbbb2222", "claude", "me@example.com", "claude-me.json")])
    await run_hourly_fold_pass()
    await run_daily_fold_pass()

    params = {"start_date": (day - timedelta(days=1)).date().isoformat(), "end_date": now.date().isoformat()}
    await prepare_read_snapshot("/api/reports", params=params)
    response = await async_client.get("/api/reports", params=params)
    assert response.status_code == 200
    payload = response.json()
    by_account = {row["usageAccount"]: row for row in payload["byAccount"]}
    assert set(by_account) == {"acc_api", _CLAUDE_A, _CLAUDE_B, "source:openrouter_sidecar"}
    assert by_account[_CLAUDE_A]["name"] == "me@example.com (Claude)"
    assert by_account[_CLAUDE_A]["kind"] == "sidecar"
    assert by_account[_CLAUDE_A]["accountId"] is None
    assert by_account[_CLAUDE_B]["name"] == "Claude sign-in cccc3333"
    assert by_account["source:openrouter_sidecar"]["name"] == "OpenRouter"
    assert by_account["acc_api"]["accountId"] == "acc_api"
    assert sum(row["costUsd"] for row in payload["byAccount"]) == pytest.approx(payload["summary"]["totalCostUsd"])
    monthly = payload["monthlyByAccount"]
    assert {row["usageAccount"] for row in monthly} == set(by_account)

    lifetime = await async_client.get("/api/reports/monthly-by-account", params={"usage_account": _CLAUDE_A})
    assert lifetime.status_code == 200
    months = lifetime.json()["months"]
    assert [row["usageAccount"] for row in months] == [_CLAUDE_A]
    assert months[0]["costUsd"] == 2.0
    assert set(months[0]) >= {
        "month",
        "name",
        "kind",
        "requests",
        "errors",
        "inputTokens",
        "cachedInputTokens",
        "outputTokens",
        "reasoningTokens",
        "costUsd",
    }


async def test_sidecar_labels_use_only_the_snapshot_email(db_setup):
    """A sign-in is named by the email CLIProxyAPI reports for it. Auth file
    names, non-email values and usage-event sources are never used: they
    are free-form and can hold credential material."""
    from app.modules.accounts.usage_accounts import describe_usage_accounts

    async with SessionLocal() as session:
        session.add_all(_events(utcnow(), "cccc3333dddd4444", "claude-opus-5", 1, source="sk-ant-secret-token"))
        await session.commit()
    await _set_sidecar_snapshot(
        [
            ("aaaa1111bbbb2222", "claude", "me@example.com", "claude-me.json"),
            ("eeee5555ffff6666", "xai", None, "sk-xai-secret.json"),
            ("cccc3333dddd4444", "claude", "sk-ant-not-an-email", "claude-b.json"),
        ]
    )
    async with SessionLocal() as session:
        labels = await describe_usage_accounts(session, [_CLAUDE_A, _CLAUDE_B, _XAI])
    assert labels[_CLAUDE_A].name == "me@example.com (Claude)"
    assert labels[_CLAUDE_B].name == "Claude sign-in cccc3333"
    assert labels[_XAI].name == "xAI sign-in eeee5555"


async def test_backfill_events_never_reuse_traffic_resolved_from_raw(db_setup):
    """Events of a day reaching into the raw window are not used: the raw
    split already resolves that day's sidecar traffic, so its events must not
    also attribute an unrelated pending row (here OpenRouter traffic of the
    same model in an hour whose raw rows are gone)."""
    hour = floor_to_hour(utcnow() - timedelta(days=3)).replace(hour=12)
    h = epoch_seconds(hour)
    async with SessionLocal() as session:
        # Retained raw starts at 12:00; its one request is served by sign-in A.
        session.add(_log("s1", hour + timedelta(minutes=1), **_claude_a(), cost=1.0))
        session.add_all(_events(hour + timedelta(minutes=1), "aaaa1111bbbb2222", "claude-opus-5", 1))
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    await _make_pending()
    # A pending OpenRouter row of the same model, at 03:00 the same day,
    # whose raw rows retention already removed.
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(
            [_hourly(h - 9 * 3600, "cc/claude-opus-5", requests=1, cost=5.0)]
        )
        await session.commit()

    await _run_backfill()

    totals = await _by_usage_account(RequestUsageHourlyRollup)
    assert totals == {_CLAUDE_A: (1, 1.0), USAGE_ACCOUNT_UNATTRIBUTED: (1, 5.0)}


async def test_backfill_events_never_match_while_resolved_traffic_shares_the_bucket(db_setup):
    """A historical day whose one event is already explained by a resolved
    row of the same model: the event must not also attribute an unrelated
    pending row (here one of another API key) to that sign-in."""
    day = floor_to_day(utcnow() - timedelta(days=300))
    d = epoch_seconds(day)
    resolved = replace(_daily(d, "cc/claude-opus-5", requests=1, cost=2.0), usage_account=_CLAUDE_A)
    pending = replace(_daily(d, "openrouter/claude-opus-5", requests=1, cost=7.0), api_key_id="key-router")
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_daily([resolved, pending])
        session.add_all(_events(day + timedelta(hours=1), "aaaa1111bbbb2222", "claude-opus-5", 1))
        await session.commit()
    await _set_state(hourly=floor_to_hour(utcnow() - timedelta(hours=3)), daily=floor_to_day(utcnow()))

    await _run_backfill()

    assert await _by_usage_account(RequestUsageDailyRollup) == {
        _CLAUDE_A: (1, 2.0),
        USAGE_ACCOUNT_UNATTRIBUTED: (1, 7.0),
    }


async def test_backfill_slices_are_capped_by_pending_rows(db_setup, monkeypatch):
    """A slice holds at most BACKFILL_MAX_PENDING_ROWS pending rows (always
    at least one whole day), so its memory is bounded; the backfill still
    converges with the same result."""
    import app.modules.accounts.usage_account_backfill as backfill_module

    start = floor_to_day(utcnow() - timedelta(days=5))
    async with SessionLocal() as session:
        session.add_all(
            [
                _log(f"s{day}", start + timedelta(days=day, hours=1), **(_claude_a() if day % 2 else _claude_b()))
                for day in range(4)
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    await _make_pending()
    monkeypatch.setattr(backfill_module, "BACKFILL_MAX_PENDING_ROWS", 1)

    async with SessionLocal() as session:
        # 2 pending rows (hourly + daily) per day: one day per slice.
        end = await backfill_module._slice_end(session, start, start + timedelta(days=7))
    assert end == start + timedelta(days=1)
    # One slice per pending day.
    assert await backfill_module.run_usage_account_backfill_pass() >= 4
    await _run_backfill()

    assert await _pending_count() == 0
    expected = {_CLAUDE_A: (2, pytest.approx(0.02)), _CLAUDE_B: (2, pytest.approx(0.02))}
    assert await _by_usage_account(RequestUsageHourlyRollup) == expected
    assert await _by_usage_account(RequestUsageDailyRollup) == expected


async def test_backfill_pages_give_the_same_result_as_one_page(db_setup, monkeypatch):
    """Keyset pages of one row each (hourly and daily, split, event and
    fallback rows mixed) reach the same attribution as one page."""
    import app.modules.accounts.usage_account_backfill as backfill_module

    hour = floor_to_hour(utcnow() - timedelta(days=3))
    old = floor_to_day(utcnow() - timedelta(days=200))
    async with SessionLocal() as session:
        await _seed_account(session, "acc_p")
        session.add_all(
            [
                _log("c1", hour + timedelta(minutes=1), account_id="acc_p", cost=0.25),
                _log("s1", hour + timedelta(minutes=2), **_claude_a(), cost=1.5),
                _log("s2", hour + timedelta(minutes=3), **_claude_b(), cost=2.25),
                _log("s3", hour + timedelta(hours=1), **_xai(), cost=0.5),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    await _make_pending()
    old_rows = [
        _hourly(epoch_seconds(old), "cc/claude-opus-5", requests=2, cost=2.0),
        _hourly(epoch_seconds(old) + 3600, "z-ai/glm-5.3", requests=1, cost=0.5),
    ]
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(old_rows)
        await RequestUsageTimeRollupRepository(session).add_daily(_daily_from(old_rows))
        session.add_all(_events(old + timedelta(minutes=5), "aaaa1111bbbb2222", "claude-opus-5", 2))
        await session.commit()
    await _reset_backfill_watermark()
    monkeypatch.setattr(backfill_module, "BACKFILL_PAGE_ROWS", 1)

    await _run_backfill()

    assert await _pending_count() == 0
    expected = {
        "acc_p": (1, 0.25),
        _CLAUDE_A: (3, 3.5),
        _CLAUDE_B: (1, 2.25),
        _XAI: (1, 0.5),
        USAGE_ACCOUNT_UNATTRIBUTED: (1, 0.5),
    }
    assert await _by_usage_account(RequestUsageHourlyRollup) == expected
    assert await _by_usage_account(RequestUsageDailyRollup) == expected


async def test_backfill_keeps_a_group_past_the_identity_cap_whole(db_setup, monkeypatch):
    """A group with more identities than a split may hold is never split on
    partial evidence: it stays whole under unattributed."""
    import app.modules.accounts.usage_account_backfill as backfill_module

    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add_all(
            [
                _log("s1", hour + timedelta(minutes=2), **_claude_a(), cost=1.0),
                _log("s2", hour + timedelta(minutes=3), **_claude_b(), cost=2.0),
                _log("s3", hour + timedelta(hours=1), **_claude_a(), cost=4.0),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await run_daily_fold_pass()
    await _make_pending()
    monkeypatch.setattr(backfill_module, "BACKFILL_MAX_GROUP_IDENTITIES", 1)

    await _run_backfill()

    # The 2-identity hour stays whole; the 1-identity hour is split. The
    # daily group then holds 2 identities too, so it stays whole.
    assert await _by_usage_account(RequestUsageHourlyRollup) == {
        USAGE_ACCOUNT_UNATTRIBUTED: (2, 3.0),
        _CLAUDE_A: (1, 4.0),
    }
    assert await _by_usage_account(RequestUsageDailyRollup) == {USAGE_ACCOUNT_UNATTRIBUTED: (3, 7.0)}


async def test_backfill_event_keys_past_the_cap_stay_unattributed(db_setup, monkeypatch):
    """The event pass decides at most BACKFILL_MAX_EVENT_KEYS keys per
    slice; candidates of later keys stay whole under unattributed."""
    import app.modules.accounts.usage_account_backfill as backfill_module

    day = floor_to_day(utcnow() - timedelta(days=200))
    d = epoch_seconds(day)
    rows = [
        _hourly(d, "cc/claude-opus-5", requests=1, cost=1.0),
        _hourly(d + 3600, "cc/claude-sonnet-5", requests=1, cost=2.0),
    ]
    async with SessionLocal() as session:
        await RequestUsageTimeRollupRepository(session).add_hourly(rows)
        session.add_all(
            [
                *_events(day + timedelta(minutes=5), "aaaa1111bbbb2222", "claude-opus-5", 1),
                *_events(day + timedelta(hours=1, minutes=5), "aaaa1111bbbb2222", "claude-sonnet-5", 1),
            ]
        )
        session.add(_log("recent", utcnow() - timedelta(days=1), account_id=None, source="claude_sidecar"))
        await session.commit()
    await _set_state(hourly=floor_to_hour(utcnow() - timedelta(hours=3)), daily=floor_to_day(utcnow()))
    # Each hourly row has a day key and an hour key: 2 keys keep only the
    # first row's keys.
    monkeypatch.setattr(backfill_module, "BACKFILL_MAX_EVENT_KEYS", 2)

    await _run_backfill()

    assert await _by_usage_account(RequestUsageHourlyRollup) == {
        _CLAUDE_A: (1, 1.0),
        USAGE_ACCOUNT_UNATTRIBUTED: (1, 2.0),
    }


async def test_backfill_splits_pending_daily_row_beside_resolved_rows(db_setup):
    """An upgrade mid-day leaves a pending and a resolved daily row for the
    same group. The pending row is split from only the hours it holds."""
    day = floor_to_day(utcnow() - timedelta(days=3))
    d = epoch_seconds(day)
    async with SessionLocal() as session:
        session.add_all(
            [
                _log("s1", day + timedelta(hours=1), **_claude_a(), cost=1.0),
                _log("s2", day + timedelta(hours=2), **_claude_b(), cost=2.0),
                _log("s3", day + timedelta(hours=20), **_claude_a(), cost=4.0),
            ]
        )
        await session.commit()
    await run_hourly_fold_pass()
    await _make_pending()
    async with SessionLocal() as session:
        # Hours after the upgrade were folded with their identity.
        await session.execute(
            update(RequestUsageHourlyRollup)
            .where(RequestUsageHourlyRollup.bucket_epoch == d + 20 * 3600)
            .values(usage_account=_CLAUDE_A)
        )
        await session.commit()
        hourly = [
            HourlyUsageRollupRow(*row)
            for row in (
                await session.execute(
                    select(
                        *(
                            getattr(RequestUsageHourlyRollup, column)
                            for column in (*_HOURLY_KEY_COLUMNS, *_HOURLY_MEASURE_COLUMNS)
                        )
                    )
                )
            ).all()
        ]
        # The daily fold merges the pending hours into one pending row and
        # writes the resolved hour as its own row.
        await RequestUsageTimeRollupRepository(session).add_daily(_daily_from(hourly))
        await session.commit()
    await _set_state(hourly=floor_to_hour(utcnow() - timedelta(hours=3)), daily=floor_to_day(utcnow()))

    await _run_backfill()

    assert await _by_usage_account(RequestUsageDailyRollup) == {_CLAUDE_A: (2, 5.0), _CLAUDE_B: (1, 2.0)}
    assert await _by_usage_account(RequestUsageHourlyRollup) == {_CLAUDE_A: (2, 5.0), _CLAUDE_B: (1, 2.0)}


async def test_cost_backfill_reaches_the_row_of_a_partly_pruned_hour(db_setup):
    """In the first retained hour, retention can remove part of a group's
    raw rows. The backfill keeps that row whole (no event attribution inside
    the raw window), so the late cost repair still finds the row that
    counted the surviving request."""
    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add_all(
            [
                _log("gone", hour + timedelta(minutes=1), source="claude_sidecar", cost=1.0, model="gpt-5.1"),
                _log("kept", hour + timedelta(minutes=30), source="claude_sidecar", cost=None, model="gpt-5.1"),
            ]
        )
        session.add_all(_events(hour + timedelta(minutes=1), "aaaa1111bbbb2222", "gpt-5.1", 2))
        await session.commit()
    await run_hourly_fold_pass()
    await _make_pending()
    async with SessionLocal() as session:
        await session.execute(RequestLog.__table__.delete().where(RequestLog.request_id == "gone"))
        await session.commit()

    await _run_backfill()
    assert await _by_usage_account(RequestUsageHourlyRollup) == {USAGE_ACCOUNT_UNATTRIBUTED: (2, 1.0)}

    async with SessionLocal() as session:
        batch = await backfill_missing_costs(session)
    assert batch.updated == 1
    async with SessionLocal() as session:
        repaired = (
            await session.execute(select(RequestLog.cost_usd).where(RequestLog.request_id == "kept"))
        ).scalar_one()
    assert await _by_usage_account(RequestUsageHourlyRollup) == {
        USAGE_ACCOUNT_UNATTRIBUTED: (2, pytest.approx(1.0 + repaired))
    }


async def test_dashboard_sidecar_auth_rows_carry_lifetime_usage(async_client, db_setup):
    from app.modules.accounts.repository import AccountsRepository

    hour = floor_to_hour(utcnow() - timedelta(days=3))
    async with SessionLocal() as session:
        session.add(_log("s1", hour, **_claude_a(), cost=2.5))
        await session.commit()
    await run_hourly_fold_pass()
    async with SessionLocal() as session:
        usage = await AccountsRepository(session).request_usage_summaries_by_usage_account()
    assert usage[_CLAUDE_A].request_count == 1
    assert usage[_CLAUDE_A].total_cost_usd == 2.5


# --- helpers ---------------------------------------------------------------------


def _claude_a() -> dict:
    return {"source": "claude_sidecar", "sidecar_provider": "claude", "sidecar_auth_index": "aaaa1111bbbb2222"}


def _claude_b() -> dict:
    return {"source": "claude_sidecar", "sidecar_provider": "claude", "sidecar_auth_index": "cccc3333dddd4444"}


def _xai() -> dict:
    return {"source": "claude_sidecar", "sidecar_provider": "xai", "sidecar_auth_index": "eeee5555ffff6666"}


def _log(
    request_id: str,
    requested_at: datetime,
    *,
    account_id: str | None = None,
    source: str | None = None,
    sidecar_provider: str | None = None,
    sidecar_auth_index: str | None = None,
    cost: float | None = 0.01,
    cached: int = 0,
    status: str = "success",
    deleted: bool = False,
    model: str = "cc/claude-opus-5",
) -> RequestLog:
    return RequestLog(
        account_id=account_id,
        request_id=request_id,
        requested_at=requested_at,
        model=model,
        status=status,
        input_tokens=100,
        output_tokens=10,
        cached_input_tokens=cached,
        cost_usd=cost,
        source=source,
        sidecar_provider=sidecar_provider,
        sidecar_auth_index=sidecar_auth_index,
        deleted_at=utcnow() if deleted else None,
    )


async def _seed_account(session, account_id: str) -> None:
    encryptor = TokenEncryptor()
    session.add(
        Account(
            id=account_id,
            email=f"{account_id}@example.com",
            plan_type="plus",
            access_token_encrypted=encryptor.encrypt("a"),
            refresh_token_encrypted=encryptor.encrypt("r"),
            id_token_encrypted=encryptor.encrypt("i"),
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        )
    )
    await session.flush()


def _events(at: datetime, auth_index: str, model: str, count: int, *, provider: str = "claude", source=None):
    return [
        ClaudeSidecarUsageEvent(
            request_id=f"ev-{auth_index}-{model}-{at.isoformat()}-{index}",
            timestamp=at + timedelta(seconds=index),
            auth_index=auth_index,
            provider=provider,
            model=model,
            source=source,
        )
        for index in range(count)
    ]


def _hourly(
    bucket_epoch: int,
    model: str,
    *,
    requests: int,
    cost: float,
    account_id: str = _S,
    is_deleted: bool = False,
    usage_account: str = USAGE_ACCOUNT_PENDING,
) -> HourlyUsageRollupRow:
    return HourlyUsageRollupRow(
        bucket_epoch=bucket_epoch,
        account_id=account_id,
        api_key_id=_S,
        model=model,
        service_tier=_S,
        request_kind="normal",
        is_deleted=is_deleted,
        usage_account=usage_account,
        request_count=requests,
        input_tokens=requests * 100,
        cost_usd=cost,
        cost_count=requests,
    )


def _daily(day_epoch: int, model: str, *, requests: int, cost: float) -> DailyUsageRollupRow:
    return DailyUsageRollupRow(
        day_epoch=day_epoch,
        account_id=_S,
        api_key_id=_S,
        model=model,
        service_tier=_S,
        request_kind="normal",
        is_deleted=False,
        usage_account=USAGE_ACCOUNT_PENDING,
        request_count=requests,
        input_tokens=requests * 100,
        cost_usd=cost,
        cost_count=requests,
    )


async def _set_sidecar_snapshot(auths: list[tuple[str, str, str | None, str]]) -> None:
    snapshot = SidecarQuotaSnapshot(
        checked_at=utcnow(),
        status="healthy",
        message=None,
        accounts=tuple(
            SidecarAuthQuota(
                name=name,
                auth_index=auth_index,
                email=email,
                status="ok",
                status_message=None,
                disabled=False,
                unavailable=False,
                quota_exceeded=False,
                next_recover_at=None,
                model_states=(),
                success=0,
                failed=0,
                last_refresh=None,
                provider=provider,
            )
            for auth_index, provider, email, name in auths
        ),
    )
    async with SessionLocal() as session:
        await SettingsRepository(session).update(claude_sidecar_quota_state_json=snapshot_to_json(snapshot))


def _daily_from(rows: list[HourlyUsageRollupRow]) -> list[DailyUsageRollupRow]:
    return [
        DailyUsageRollupRow(row.bucket_epoch // DAILY_BUCKET_SECONDS * DAILY_BUCKET_SECONDS, *astuple(row)[1:])
        for row in rows
    ]


async def _by_usage_account(table) -> dict[str, tuple[int, float]]:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(table.usage_account, func.sum(table.request_count), func.sum(table.cost_usd)).group_by(
                    table.usage_account
                )
            )
        ).all()
    return {identity: (int(requests), pytest.approx(float(cost))) for identity, requests, cost in rows}


async def _grand_totals(table) -> tuple:
    async with SessionLocal() as session:
        row = (
            await session.execute(select(*(func.sum(getattr(table, column)) for column in _HOURLY_MEASURE_COLUMNS)))
        ).one()
    return tuple(round(value, 9) if isinstance(value, float) else value for value in row)


async def _make_pending() -> None:
    """Reproduce a store migrated from before the dimension existed: fold
    output merged per legacy key under the pending value, backfill unarmed."""
    for table, key in ((RequestUsageHourlyRollup, "bucket_epoch"), (RequestUsageDailyRollup, "day_epoch")):
        async with SessionLocal() as session:
            columns = [key, "account_id", "api_key_id", "model", "service_tier", "request_kind", "is_deleted"]
            grouped = (
                await session.execute(
                    select(
                        *(getattr(table, column) for column in columns),
                        *(func.sum(getattr(table, column)) for column in _HOURLY_MEASURE_COLUMNS),
                    ).group_by(*(getattr(table, column) for column in columns))
                )
            ).all()
            await session.execute(table.__table__.delete())
            row_type = HourlyUsageRollupRow if table is RequestUsageHourlyRollup else DailyUsageRollupRow
            rows = [row_type(*values[:7], USAGE_ACCOUNT_PENDING, *values[7:]) for values in grouped]
            repo = RequestUsageTimeRollupRepository(session)
            await (repo.add_hourly(rows) if table is RequestUsageHourlyRollup else repo.add_daily(rows))
            await session.commit()
    await _reset_backfill_watermark()


async def _reset_backfill_watermark() -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(AccountUsageRollupState)
            .where(AccountUsageRollupState.id == 1)
            .values(usage_account_backfilled_through=datetime(1970, 1, 1))
        )
        await session.commit()


async def _set_state(*, hourly: datetime, daily: datetime) -> None:
    async with SessionLocal() as session:
        await session.merge(
            AccountUsageRollupState(
                id=1,
                folded_through=hourly,
                hourly_folded_through=hourly,
                conversation_folded_through=hourly,
                daily_folded_through=daily,
                reports_folded_through=hourly,
                upgrade_repair_from=None,
                usage_account_backfilled_through=datetime(1970, 1, 1),
            )
        )
        await session.commit()


async def _run_backfill() -> None:
    for _ in range(50):
        if await run_usage_account_backfill_pass() == 0:
            return
    raise AssertionError("usage-account backfill did not converge")


async def _pending_count() -> int:
    async with SessionLocal() as session:
        total = 0
        for table in (RequestUsageHourlyRollup, RequestUsageDailyRollup):
            total += (
                await session.execute(
                    select(func.count()).select_from(table).where(table.usage_account == USAGE_ACCOUNT_PENDING)
                )
            ).scalar_one()
    return total
