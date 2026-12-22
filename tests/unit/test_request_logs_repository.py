from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import ResourceClosedError

from app.db.models import CostSource, ExternalPriceStatus, ModelSource, RequestLog
from app.db.session import SessionLocal
from app.modules.request_logs import repository as repository_module
from app.modules.request_logs.repository import RequestLogsRepository


@pytest.fixture(autouse=True)
def _clear_recent_count_cache_between_tests():
    repository_module._clear_recent_count_cache()
    yield
    repository_module._clear_recent_count_cache()


@pytest.mark.asyncio
async def test_add_log_ignores_closed_transaction(monkeypatch, db_setup) -> None:
    # The insert now executes eagerly (Core insert instead of a unit-of-work
    # flush inside commit), so the schema must exist; the contract under test
    # is unchanged: a ResourceClosedError commit is swallowed and the built
    # log row is still returned.
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        async def _commit_failure() -> None:
            raise ResourceClosedError("This transaction is closed")

        async def _refresh_failure(_: object) -> None:
            raise AssertionError("refresh should not be called after commit failure")

        monkeypatch.setattr(session, "commit", _commit_failure)
        monkeypatch.setattr(session, "refresh", _refresh_failure)

        log = await repo.add_log(
            account_id=None,
            request_id="req",
            model="gpt-5.2",
            input_tokens=1000,
            output_tokens=500,
            latency_ms=1,
            status="success",
            error_code=None,
            plan_type="plus",
        )

        assert log.request_id == "req"
        assert log.cost_usd is not None


@pytest.mark.asyncio
async def test_add_log_computes_cost_for_prefixed_claude_sidecar_model(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_claude_sidecar",
            model="cp-claude-fable-5",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            latency_ms=1,
            status="success",
            error_code=None,
            source="claude_sidecar",
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        # Fable 5: $10/M input + $50/M output
        assert persisted.cost_usd == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_add_log_computes_cost_for_cc_prefixed_claude_opus_5(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_claude_opus_5",
            model="cc/claude-opus-5",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cached_input_tokens=500_000,
            latency_ms=1,
            status="success",
            error_code=None,
            source="claude_sidecar",
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        # Opus 5: $5/M uncached input + $0.50/M cache-hit + $25/M output
        assert persisted.cost_usd == pytest.approx(27.75)


@pytest.mark.asyncio
async def test_add_log_computes_cost_for_gpt_6_astra(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_gpt_6_astra",
            model="gpt-6-astra",
            input_tokens=200_000,
            output_tokens=1_000_000,
            cached_input_tokens=100_000,
            latency_ms=1,
            status="success",
            error_code=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        # Astra short-context: $10/M uncached input + $1/M cache-hit + $50/M output
        assert persisted.cost_usd == pytest.approx(51.1)
        assert persisted.cost_source == CostSource.STATIC_TABLE.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_cost"),
    [
        ("gpt-6-sol", 10.22),
        ("codex/gpt-6-sol", 10.22),
        ("gpt-6-luna", 0.511),
        ("openai/gpt-6-luna", 0.511),
        # 6.1 Sol halves 6 Sol's cache-read rate: $0.10/M instead of $0.20/M.
        ("gpt-6.1-sol", 10.21),
        ("codex/gpt-6.1-sol-2026-10-01", 10.21),
    ],
)
async def test_add_log_computes_cost_for_gpt_6_sol_and_luna(db_setup, model: str, expected_cost: float) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id=f"req_{model.replace('/', '_')}",
            model=model,
            input_tokens=200_000,
            output_tokens=1_000_000,
            cached_input_tokens=100_000,
            latency_ms=1,
            status="success",
            error_code=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd == pytest.approx(expected_cost)
        assert persisted.cost_source == CostSource.STATIC_TABLE.value


@pytest.mark.asyncio
async def test_add_log_persists_request_and_connection_kinds(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_kind",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
            request_kind="warmup",
            connection_request_kind="prewarm",
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.request_kind == "warmup"
        assert persisted.connection_request_kind == "prewarm"


@pytest.mark.asyncio
async def test_add_log_persists_passed_cost_usd_and_skips_pricing_table(db_setup) -> None:
    """When an explicit cost_usd is provided, it should be persisted directly without pricing-table fallback."""
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        # Use a model with NO pricing entry to ensure fallback would return None.
        saved = await repo.add_log(
            account_id=None,
            request_id="req_explicit_cost",
            model="unknown-model-no-pricing",
            input_tokens=1000,
            output_tokens=500,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=0.042,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd == 0.042


@pytest.mark.asyncio
async def test_add_log_falls_back_to_pricing_table_when_cost_usd_none(db_setup) -> None:
    """When cost_usd is None (default), the pricing table should be used."""
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_fallback",
            model="gpt-5.2",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        # gpt-5.2 pricing: $1.75/M input + $14/M output = $15.75
        assert persisted.cost_usd == pytest.approx(15.75)


async def test_request_log_listing_preserves_optional_affinity_metadata(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repository = RequestLogsRepository(session)
        await repository.add_log(
            account_id=None,
            request_id="affinity-observed",
            model="gpt-5.4",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
            sticky_key_source="payload",
            sticky_kind="prompt_cache",
            sticky_key_hash="ba7816bf8f01cfea",
        )
    async with SessionLocal() as session:
        result = await RequestLogsRepository(session).list_recent()
        assert result.total == 1
        assert result.logs[0].sticky_key_source == "payload"
        assert result.logs[0].sticky_kind == "prompt_cache"
        assert result.logs[0].sticky_key_hash == "ba7816bf8f01cfea"


@pytest.mark.asyncio
async def test_add_log_persists_normalized_conversation_id(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_conversation",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
            conversation_id=" conv-a ",
        )
        empty = await repo.add_log(
            account_id=None,
            request_id="req_conversation_empty",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
            conversation_id=" ",
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        empty_persisted = await session.scalar(select(RequestLog).where(RequestLog.id == empty.id))

    assert persisted is not None
    assert persisted.conversation_id == "conv-a"
    assert empty_persisted is not None
    assert empty_persisted.conversation_id is None


@pytest.mark.asyncio
async def test_aggregate_conversations_by_bucket_deduplicates_model_service_groups_and_excludes_warmups(
    db_setup,
) -> None:
    del db_setup
    since = datetime(2026, 7, 21, 0, 0, 0)
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)
        for request_id, model, service_tier, conversation_id, request_kind in (
            ("conversation_bucket_1", "gpt-5.1", None, "conv-a", "normal"),
            ("conversation_bucket_2", "gpt-5.2", "priority", " conv-a ", "normal"),
            ("conversation_bucket_3", "gpt-5.1", None, "conv-b", "normal"),
            ("conversation_bucket_warmup", "gpt-5.1", None, "conv-warmup", "warmup"),
        ):
            await repo.add_log(
                account_id=None,
                request_id=request_id,
                model=model,
                service_tier=service_tier,
                input_tokens=0,
                output_tokens=0,
                latency_ms=1,
                status="success",
                error_code=None,
                conversation_id=conversation_id,
                request_kind=request_kind,
                requested_at=since + timedelta(minutes=5),
            )

        buckets = await repo.aggregate_conversations_by_bucket(since, bucket_seconds=3600)

    assert [(bucket.bucket_epoch, bucket.conversation_count) for bucket in buckets] == [
        (int(since.replace(tzinfo=timezone.utc).timestamp()), 2),
    ]


@pytest.mark.asyncio
async def test_aggregate_activity_counts_only_nonblank_conversation_requests(db_setup) -> None:
    del db_setup
    since = datetime(2026, 7, 21, 0, 0, 0)
    until = since + timedelta(hours=1)

    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)
        for request_id, conversation_id, request_kind in (
            ("conv-request-1", "conv-a", "normal"),
            ("conv-request-2", " conv-a ", "normal"),
            ("conv-request-3", "conv-b", "normal"),
            ("conv-request-4", "conv-b", "normal"),
            ("no-conversation-1", None, "normal"),
            ("no-conversation-2", "   ", "normal"),
            ("warmup-conversation", "conv-warmup", "warmup"),
        ):
            await repo.add_log(
                account_id=None,
                request_id=request_id,
                model="gpt-5.2",
                input_tokens=0,
                output_tokens=0,
                latency_ms=1,
                status="success",
                error_code=None,
                conversation_id=conversation_id,
                request_kind=request_kind,
                requested_at=since + timedelta(minutes=5),
            )

        aggregate = await repo.aggregate_activity_between(since, until)

    assert aggregate.request_count == 6
    assert aggregate.conversation_count == 2
    assert aggregate.conversation_request_count == 4


@pytest.mark.asyncio
async def test_aggregate_request_activity_bounds_raw_tail_by_requested_at(monkeypatch) -> None:
    session = AsyncMock()
    session.get_bind = MagicMock(return_value=SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    since = datetime(2026, 7, 1)
    until = datetime(2026, 7, 2)
    session.execute.return_value = SimpleNamespace(all=lambda: [SimpleNamespace(label="2026-07-01", request_count=2)])
    monkeypatch.setattr(
        repository_module,
        "sum_labeled_hourly_window",
        AsyncMock(
            return_value=(
                {"2026-07-01": 3},
                [("2026-07-01", (since, until))],
            )
        ),
    )
    hourly_reader = AsyncMock(side_effect=AssertionError("activity must not materialize hourly rows"))
    monkeypatch.setattr(repository_module, "read_hourly_window", hourly_reader)

    result = await RequestLogsRepository(session).aggregate_request_activity([("2026-07-01", since, until)])

    assert [(day.date, day.requests) for day in result] == [("2026-07-01", 5)]
    hourly_reader.assert_not_awaited()
    statement = str(session.execute.await_args.args[0])
    assert "request_logs.requested_at >=" in statement
    assert "request_logs.requested_at <" in statement


@pytest.mark.asyncio
async def test_aggregate_request_activity_batches_folded_windows_and_merges_raw_complements(monkeypatch) -> None:
    session = AsyncMock()
    since = datetime(2026, 7, 1)
    windows = [
        (f"2026-07-{index + 1:03d}", since + timedelta(days=index), since + timedelta(days=index + 1))
        for index in range(repository_module._REQUEST_ACTIVITY_SQL_BATCH_SIZE + 1)
    ]
    folded_batch_sizes: list[int] = []

    async def _sum_labeled_hourly_window(_session, window_batch, *, filters):
        del _session, filters
        folded_batch_sizes.append(len(window_batch))
        folded_counts = {}
        if len(folded_batch_sizes) == 1:
            folded_counts[windows[0][0]] = 2
        else:
            folded_counts[windows[-1][0]] = 5
        return folded_counts, [(label, (start, end)) for label, start, end in window_batch]

    monkeypatch.setattr(repository_module, "sum_labeled_hourly_window", _sum_labeled_hourly_window)
    raw_rows = iter(
        [
            [SimpleNamespace(label=windows[0][0], request_count=4)],
            [SimpleNamespace(label=windows[-1][0], request_count=6)],
        ]
    )

    async def _execute(_statement):
        return SimpleNamespace(all=lambda: next(raw_rows))

    session.execute.side_effect = _execute

    result = await RequestLogsRepository(session).aggregate_request_activity(windows)

    assert folded_batch_sizes == [repository_module._REQUEST_ACTIVITY_SQL_BATCH_SIZE, 1]
    assert session.execute.await_count == 2
    assert [(day.date, day.requests) for day in result] == [
        (windows[0][0], 6),
        (windows[-1][0], 11),
    ]


@pytest.mark.asyncio
async def test_add_log_does_not_recalculate_unpriced_model_source_cost(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        session.add(
            ModelSource(
                id="source_unpriced",
                name="source unpriced",
                base_url="https://source-unpriced.example.invalid/v1",
            )
        )
        await session.commit()
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            model_source_id="source_unpriced",
            request_id="req_source_unpriced",
            model="gpt-5.2",
            input_tokens=10_000,
            output_tokens=5_000,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd == 0.0
        assert persisted.cost_source == CostSource.OPERATOR_CONFIGURED.value


@pytest.mark.asyncio
async def test_add_log_labels_model_source_costs_operator_configured_with_and_without_usage(db_setup) -> None:
    """One source must not produce two provenances.

    A model source prices its own traffic from operator-configured rates. Those
    rates yield ``0.0`` when they are unset and usage exists, and ``None`` when
    there is no usage at all; neither means "the upstream told us what it billed".
    """

    del db_setup
    async with SessionLocal() as session:
        session.add(
            ModelSource(
                id="source_provenance",
                name="source provenance",
                base_url="https://source-provenance.example.invalid/v1",
            )
        )
        await session.commit()
        repo = RequestLogsRepository(session)

        with_usage = await repo.add_log(
            account_id=None,
            model_source_id="source_provenance",
            request_id="req_source_provenance_usage",
            model="gpt-5.2",
            input_tokens=10_000,
            output_tokens=5_000,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=0.0,
        )
        without_usage = await repo.add_log(
            account_id=None,
            model_source_id="source_provenance",
            request_id="req_source_provenance_no_usage",
            model="gpt-5.2",
            input_tokens=None,
            output_tokens=None,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=None,
        )

        for saved in (with_usage, without_usage):
            persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
            assert persisted is not None
            assert persisted.cost_usd == 0.0
            assert persisted.cost_source == CostSource.OPERATOR_CONFIGURED.value


@pytest.mark.asyncio
async def test_add_log_keeps_an_unresolved_external_row_null_rather_than_glob_priced(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_unresolved_external",
            model="orcarouter/gpt-4o-lookalike",
            source="orcarouter_sidecar",
            input_tokens=10_000,
            output_tokens=5_000,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=None,
            price_status=ExternalPriceStatus.UNRESOLVED.value,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd is None
        assert persisted.cost_source is None


@pytest.mark.asyncio
async def test_update_model_for_request_does_not_reprice_a_resolved_external_row(db_setup) -> None:
    """Relabelling a model must not overwrite a cost that came from a catalog."""

    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_external_relabel",
            model="orcarouter/some-model",
            source="orcarouter_sidecar",
            input_tokens=10_000,
            output_tokens=5_000,
            latency_ms=1,
            status="success",
            error_code=None,
            cost_usd=0.0123,
            cost_source=CostSource.CATALOG_CALCULATED.value,
            price_status=ExternalPriceStatus.RESOLVED.value,
        )

        updated = await repo.update_model_for_request("req_external_relabel", "gpt-5.2")
        assert updated == 1

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.model == "gpt-5.2"
        assert persisted.cost_usd == pytest.approx(0.0123)
        assert persisted.cost_source == CostSource.CATALOG_CALCULATED.value


@pytest.mark.asyncio
async def test_add_log_persists_archive_request_id(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        explicit = await repo.add_log(
            account_id=None,
            request_id="resp_downstream",
            archive_request_id="req_archive_origin",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
        )
        fallback = await repo.add_log(
            account_id=None,
            request_id="req_archive_same",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            status="success",
            error_code=None,
        )

        explicit_persisted = await session.scalar(select(RequestLog).where(RequestLog.id == explicit.id))
        fallback_persisted = await session.scalar(select(RequestLog).where(RequestLog.id == fallback.id))

    assert explicit_persisted is not None
    assert explicit_persisted.request_id == "resp_downstream"
    assert explicit_persisted.archive_request_id == "req_archive_origin"
    assert fallback_persisted is not None
    assert fallback_persisted.archive_request_id == "req_archive_same"


@pytest.mark.asyncio
async def test_add_log_persists_zero_cost_for_explicit_free_sidecar_model(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_free_sidecar_model",
            model="nvidia/nemotron-3-ultra-550b-a55b:free",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            latency_ms=1,
            status="success",
            error_code=None,
            source="openrouter_sidecar",
            cost_usd=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_add_log_persists_zero_cost_for_known_opaque_omniroute_free_model(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_opaque_free_omniroute_model",
            model="oc/big-pickle",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            latency_ms=1,
            status="success",
            error_code=None,
            source="omniroute_sidecar",
            cost_usd=None,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))
        assert persisted is not None
        assert persisted.cost_usd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_add_log_persists_ttft_phase_and_prewarm_fields(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        repo = RequestLogsRepository(session)

        saved = await repo.add_log(
            account_id=None,
            request_id="req_phase",
            model="gpt-5.2",
            input_tokens=50000,
            output_tokens=5,
            latency_ms=1000,
            status="success",
            error_code=None,
            latency_first_token_ms=900,
            latency_queue_ms=77,
            latency_response_created_ms=210,
            latency_first_upstream_event_ms=180,
            latency_response_create_gate_wait_ms=50,
            latency_bridge_queue_wait_ms=40,
            prewarm_status="success",
            prewarm_latency_ms=120,
            session_previous_gap_ms=180000,
        )

        persisted = await session.scalar(select(RequestLog).where(RequestLog.id == saved.id))

    assert persisted is not None
    assert persisted.latency_queue_ms == 77
    assert persisted.latency_response_created_ms == 210
    assert persisted.latency_first_upstream_event_ms == 180
    assert persisted.latency_response_create_gate_wait_ms == 50
    assert persisted.latency_bridge_queue_wait_ms == 40
    assert persisted.prewarm_status == "success"
    assert persisted.prewarm_latency_ms == 120
    assert persisted.session_previous_gap_ms == 180000


@pytest.mark.asyncio
async def test_find_latest_account_id_for_response_id_prefers_session_then_falls_back_to_api_key_scope() -> None:
    session = AsyncMock()
    repo = RequestLogsRepository(session)
    executed_sql: list[str] = []
    owner_requested_at = datetime(2026, 7, 11, 12, 0, 0)
    returned_values = iter(
        [
            ("acc_latest", None, None),
            ("acc_scoped", None, None),
            ("acc_session", owner_requested_at, "sid_terminal_a"),
            None,
            ("acc_scoped", None, None),
            None,
        ]
    )

    async def _execute(statement):
        executed_sql.append(str(statement))
        value = next(returned_values)
        return SimpleNamespace(one_or_none=lambda: value)

    session.execute.side_effect = _execute

    owner_any = await repo.find_latest_account_id_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id=None,
    )
    owner_scoped = await repo.find_latest_account_id_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id="api_key_1",
    )
    owner_session = await repo.find_latest_owner_record_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id="api_key_1",
        session_id="sid_terminal_a",
    )
    owner_session_fallback = await repo.find_latest_account_id_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id="api_key_1",
        session_id="sid_terminal_b",
    )
    owner_missing = await repo.find_latest_account_id_for_response_id(
        response_id="resp_missing_owner",
        api_key_id=None,
    )

    assert owner_any == "acc_latest"
    assert owner_scoped == "acc_scoped"
    assert owner_session is not None
    assert owner_session.account_id == "acc_session"
    assert owner_session.requested_at == owner_requested_at
    assert owner_session.session_id == "sid_terminal_a"
    assert owner_session_fallback == "acc_scoped"
    assert owner_missing is None
    assert "request_logs.api_key_id = :api_key_id_1" not in executed_sql[0]
    assert "request_logs.api_key_id = :api_key_id_1" in executed_sql[1]
    assert "request_logs.session_id = :session_id_1" in executed_sql[2]
    assert "request_logs.session_id = :session_id_1" in executed_sql[3]
    assert "request_logs.session_id = :session_id_1" not in executed_sql[4]


@pytest.mark.asyncio
async def test_find_latest_account_id_for_response_id_ignores_blank_response_id() -> None:
    session = AsyncMock()
    repo = RequestLogsRepository(session)

    owner = await repo.find_latest_account_id_for_response_id(
        response_id="   ",
        api_key_id="api_key_1",
        session_id="sid_terminal_a",
    )

    assert owner is None
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_find_latest_account_id_for_response_id_ignores_blank_session_id_scope() -> None:
    session = AsyncMock()
    repo = RequestLogsRepository(session)
    executed_sql: list[str] = []

    async def _execute(statement):
        executed_sql.append(str(statement))
        return SimpleNamespace(one_or_none=lambda: ("acc_scoped", None, None))

    session.execute.side_effect = _execute

    owner = await repo.find_latest_account_id_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id="api_key_1",
        session_id="   ",
    )

    assert owner == "acc_scoped"
    assert len(executed_sql) == 1
    assert "request_logs.session_id = :session_id_1" not in executed_sql[0]


@pytest.mark.asyncio
async def test_find_latest_account_id_for_response_id_falls_back_when_session_scope_owner_is_blank() -> None:
    session = AsyncMock()
    repo = RequestLogsRepository(session)
    executed_sql: list[str] = []
    returned_values = iter([("   ", None, "sid_terminal_a"), ("acc_fallback", None, None)])

    async def _execute(statement):
        executed_sql.append(str(statement))
        return SimpleNamespace(one_or_none=lambda: next(returned_values))

    session.execute.side_effect = _execute

    owner = await repo.find_latest_account_id_for_response_id(
        response_id="resp_lookup_owner",
        api_key_id="api_key_1",
        session_id="sid_terminal_a",
    )

    assert owner == "acc_fallback"
    assert len(executed_sql) == 2
    assert "request_logs.session_id = :session_id_1" in executed_sql[0]
    assert "request_logs.session_id = :session_id_1" not in executed_sql[1]


def _conversation_count_session(count: int = 3) -> tuple[AsyncMock, list[str]]:
    session = AsyncMock()
    session.get_bind = MagicMock(return_value=SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    count_queries: list[str] = []

    async def _execute(statement):
        sql = str(statement)
        if sql.lstrip().upper().startswith("SELECT COUNT"):
            count_queries.append(sql)
        return SimpleNamespace(scalar_one=lambda: count, all=lambda: [])

    session.execute.side_effect = _execute
    return session, count_queries


@pytest.mark.asyncio
async def test_conversation_count_cache_hits_for_same_timeframe(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session()
    repo = RequestLogsRepository(session)
    since = datetime(2026, 7, 20, 12, 0, 0)

    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since)
    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since)

    assert len(count_queries) == 1


@pytest.mark.asyncio
async def test_conversation_count_cache_normalizes_search_whitespace(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session()
    repo = RequestLogsRepository(session)
    since = datetime(2026, 7, 20, 12, 0, 0)

    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since, search=None)
    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since, search="foo")
    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since, search="  foo  ")

    assert len(count_queries) == 2


@pytest.mark.asyncio
async def test_conversation_count_cache_misses_for_different_timeframe(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session()
    repo = RequestLogsRepository(session)
    since = datetime(2026, 7, 20, 12, 0, 0)

    await repo.list_conversations(cache_mode="timeframe", timeframe="7d", since=since)
    await repo.list_conversations(cache_mode="timeframe", timeframe="30d", since=since)

    assert len(count_queries) == 2


@pytest.mark.asyncio
async def test_conversation_count_cache_uses_legacy_since_identity(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session()
    repo = RequestLogsRepository(session)
    first_since = datetime(2026, 7, 20, 12, 0, 0)
    second_since = first_since - timedelta(hours=1)

    await repo.list_conversations(cache_mode="since", since=first_since)
    await repo.list_conversations(cache_mode="since", since=first_since)
    await repo.list_conversations(cache_mode="since", since=second_since)

    assert len(count_queries) == 2


@pytest.mark.asyncio
async def test_conversation_count_cache_namespaces_timeframe_and_since_modes(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session()
    repo = RequestLogsRepository(session)
    now = datetime(2026, 7, 27, 12, 0, 0)
    thirty_days_ago = now - timedelta(days=30)

    await repo.list_conversations(cache_mode="timeframe", timeframe="30d", since=thirty_days_ago)
    await repo.list_conversations(cache_mode="since", since=thirty_days_ago)

    assert len(count_queries) == 2


@pytest.mark.asyncio
async def test_conversation_count_cache_evicts_oldest_entry_at_256_entries(monkeypatch) -> None:
    monkeypatch.setattr(repository_module, "_COUNT_CACHE_TTL_SECONDS", 30.0)
    session, count_queries = _conversation_count_session(count=7)
    repo = RequestLogsRepository(session)
    since = datetime(2026, 7, 20, 12, 0, 0)

    for index in range(257):
        await repo.list_conversations(
            cache_mode="timeframe",
            timeframe="7d",
            since=since,
            search=f"conversation-{index}",
        )
    result = await repo.list_conversations(
        cache_mode="timeframe",
        timeframe="7d",
        since=since,
        search="conversation-0",
    )

    assert result.total == 7
    assert len(count_queries) == 258
