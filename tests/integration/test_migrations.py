from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from anyio import to_thread
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.auth import DEFAULT_PLAN
from app.core.auth.dashboard_session_ttl import (
    DEFAULT_DASHBOARD_SESSION_TTL_SECONDS,
    REMOTE_DASHBOARD_SESSION_TTL_SECONDS,
)
from app.core.clients.claude_sidecar import SidecarPrefix
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow

try:
    from app.db.alembic.revision_ids import OLD_TO_NEW_REVISION_MAP

    _HAS_REVISION_REMAP = True
except ImportError:
    OLD_TO_NEW_REVISION_MAP = {
        "001_normalize_account_plan_types": "001_normalize_account_plan_types",
        "004_add_accounts_chatgpt_account_id": "004_add_accounts_chatgpt_account_id",
    }
    _HAS_REVISION_REMAP = False

from app.db.migrate import (
    LEGACY_MIGRATION_ORDER,
    check_schema_drift,
    inspect_migration_state,
    run_startup_migrations,
    run_upgrade,
)
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.sidecar_routing import parse_sidecar_prefixes
from app.modules.settings.service import _validate_unique_sidecar_prefixes

try:
    from app.db.migrate import check_migration_policy as _check_migration_policy
except ImportError:
    check_migration_policy: Callable[[str], tuple[str, ...]] | None = None
else:
    check_migration_policy = _check_migration_policy
pytestmark = pytest.mark.integration
_DATABASE_URL = get_settings().database_url
_HEAD_REVISION = inspect_migration_state(_DATABASE_URL).head_revision
_STAMPED_AFTER_LEGACY_PREFIX_4 = OLD_TO_NEW_REVISION_MAP["004_add_accounts_chatgpt_account_id"]
_STAMPED_AFTER_LEGACY_PREFIX_1 = OLD_TO_NEW_REVISION_MAP["001_normalize_account_plan_types"]


def _is_postgresql_database_url(url: str) -> bool:
    return url.startswith("postgresql+")


def _make_account(account_id: str, email: str, plan_type: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=email,
        plan_type=plan_type,
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


@pytest.mark.asyncio
async def test_run_startup_migrations_preserves_unknown_plan_types(db_setup):
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        await repo.upsert(_make_account("acc_one", "one@example.com", "education"))
        await repo.upsert(_make_account("acc_two", "two@example.com", "PRO"))
        await repo.upsert(_make_account("acc_three", "three@example.com", ""))

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION
    assert result.bootstrap.stamped_revision is None

    async with SessionLocal() as session:
        acc_one = await session.get(Account, "acc_one")
        acc_two = await session.get(Account, "acc_two")
        acc_three = await session.get(Account, "acc_three")
        assert acc_one is not None
        assert acc_two is not None
        assert acc_three is not None
        assert acc_one.plan_type == "education"
        assert acc_two.plan_type == "pro"
        assert acc_three.plan_type == DEFAULT_PLAN

    rerun = await run_startup_migrations(_DATABASE_URL)
    assert rerun.current_revision == _HEAD_REVISION


def test_staged_limit_warmup_reset_threshold_is_nullable_unbackfilled_and_reversible(tmp_path: Path):
    db_path = tmp_path / "staged_limit_warmup_threshold.db"
    config = Config()
    config.set_main_option(
        "script_location",
        str((Path(__file__).resolve().parents[2] / "app/db/alembic").resolve()),
    )
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    # The staged revision owns the nullable, unbackfilled shape. The activation
    # revision that follows it makes the same column non-null with the 0.0
    # default, so this test pins the stage on the revision itself rather than
    # on the head, which the activation migration owns.
    previous_revision = "20261211_000000_merge_cache_write_and_model_source_heads"
    staged_revision = "20261212_000000_stage_limit_warmup_zero_compat"
    command.upgrade(config, previous_revision)
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        assert "limit_warmup_reset_threshold_percent" not in {
            str(column["name"]) for column in inspector.get_columns("dashboard_settings")
        }
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT limit_warmup_exhausted_threshold_percent FROM dashboard_settings WHERE id = 1")
                ).scalar_one()
                == 99.0
            )
    finally:
        engine.dispose()

    command.upgrade(config, staged_revision)
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        columns = {str(column["name"]): column for column in inspector.get_columns("dashboard_settings")}
        assert columns["limit_warmup_reset_threshold_percent"]["nullable"] is True
        assert columns["limit_warmup_reset_threshold_percent"]["default"] is None
        with engine.connect() as connection:
            values = connection.execute(
                text(
                    "SELECT limit_warmup_reset_threshold_percent, "
                    "limit_warmup_exhausted_threshold_percent FROM dashboard_settings WHERE id = 1"
                )
            ).one()
        assert values == (None, 99.0)
    finally:
        engine.dispose()

    command.downgrade(config, previous_revision)
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        columns = {str(column["name"]) for column in inspector.get_columns("dashboard_settings")}
        assert "limit_warmup_reset_threshold_percent" not in columns
        assert "limit_warmup_exhausted_threshold_percent" in columns
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT limit_warmup_exhausted_threshold_percent FROM dashboard_settings WHERE id = 1")
                ).scalar_one()
                == 99.0
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_run_startup_migrations_bootstraps_legacy_history(db_setup):
    async with SessionLocal() as session:
        await session.execute(
            text(
                """
                CREATE TABLE schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
        )
        for index, migration_name in enumerate(LEGACY_MIGRATION_ORDER[:4]):
            await session.execute(
                text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :applied_at)"),
                {"name": migration_name, "applied_at": f"2026-02-13T00:00:0{index}Z"},
            )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)

    assert result.bootstrap.stamped_revision == _STAMPED_AFTER_LEGACY_PREFIX_4
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        revision_rows = await session.execute(text("SELECT version_num FROM alembic_version"))
        revisions = [str(row[0]) for row in revision_rows.fetchall()]
        assert revisions == [_HEAD_REVISION]


@pytest.mark.asyncio
async def test_run_startup_migrations_skips_legacy_stamp_when_required_tables_missing(db_setup):
    async with SessionLocal() as session:
        await session.execute(text("DROP TABLE dashboard_settings"))
        await session.execute(
            text(
                """
                CREATE TABLE schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
        )
        for index, migration_name in enumerate(LEGACY_MIGRATION_ORDER[:4]):
            await session.execute(
                text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :applied_at)"),
                {"name": migration_name, "applied_at": f"2026-02-13T00:00:0{index}Z"},
            )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)

    assert result.bootstrap.stamped_revision is None
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        setting_id = await session.execute(text("SELECT id FROM dashboard_settings WHERE id = 1"))
        assert setting_id.scalar_one() == 1


@pytest.mark.asyncio
async def test_run_startup_migrations_handles_unknown_legacy_rows(db_setup):
    async with SessionLocal() as session:
        await session.execute(
            text(
                """
                CREATE TABLE schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
        )
        await session.execute(
            text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :applied_at)"),
            {"name": "001_normalize_account_plan_types", "applied_at": "2026-02-13T00:00:00Z"},
        )
        await session.execute(
            text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :applied_at)"),
            {"name": "900_custom_hotfix", "applied_at": "2026-02-13T00:00:01Z"},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)

    assert result.bootstrap.stamped_revision == _STAMPED_AFTER_LEGACY_PREFIX_1
    assert result.bootstrap.unknown_migrations == ("900_custom_hotfix",)
    assert result.current_revision == _HEAD_REVISION


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_REVISION_REMAP, reason="requires revision remap support")
async def test_run_startup_migrations_auto_remaps_legacy_alembic_revision_ids(db_setup):
    await run_startup_migrations(_DATABASE_URL)
    await _omit_context_tables_from_historical_schema()

    legacy_head = "013_add_dashboard_settings_routing_strategy"
    async with SessionLocal() as session:
        await session.execute(text("UPDATE alembic_version SET version_num = :legacy"), {"legacy": legacy_head})
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        revision_rows = await session.execute(text("SELECT version_num FROM alembic_version"))
        revisions = sorted(str(row[0]) for row in revision_rows.fetchall())
        assert revisions == [_HEAD_REVISION]


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_REVISION_REMAP, reason="requires revision remap support")
async def test_run_startup_migrations_auto_remaps_firewall_legacy_revision_id(db_setup):
    await run_startup_migrations(_DATABASE_URL)
    await _omit_context_tables_from_historical_schema()

    legacy_firewall_revision = "014_add_api_firewall_allowlist"
    async with SessionLocal() as session:
        await session.execute(
            text("UPDATE alembic_version SET version_num = :legacy"),
            {"legacy": legacy_firewall_revision},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        revision_rows = await session.execute(text("SELECT version_num FROM alembic_version"))
        revisions = sorted(str(row[0]) for row in revision_rows.fetchall())
        assert revisions == [_HEAD_REVISION]


@pytest.mark.asyncio
@pytest.mark.skipif(not _HAS_REVISION_REMAP, reason="requires revision remap support")
async def test_run_startup_migrations_handles_legacy_schema_table_and_legacy_alembic_id_together(db_setup):
    await run_startup_migrations(_DATABASE_URL)
    await _omit_context_tables_from_historical_schema()

    async with SessionLocal() as session:
        await session.execute(
            text(
                """
                CREATE TABLE schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
        )
        for index, migration_name in enumerate(LEGACY_MIGRATION_ORDER[:3]):
            await session.execute(
                text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :applied_at)"),
                {"name": migration_name, "applied_at": f"2026-02-13T00:00:0{index}Z"},
            )
        await session.execute(
            text("UPDATE alembic_version SET version_num = :legacy"),
            {"legacy": "013_add_dashboard_settings_routing_strategy"},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.bootstrap.stamped_revision is None
    assert result.current_revision == _HEAD_REVISION


@pytest.mark.asyncio
@pytest.mark.skipif(
    (not _is_postgresql_database_url(_DATABASE_URL)) or check_migration_policy is None,
    reason="PostgreSQL-only migration contract test",
)
async def test_postgresql_migration_contract_policy_and_drift_match(db_setup):
    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    assert check_migration_policy is not None
    assert check_migration_policy(_DATABASE_URL) == ()
    assert check_schema_drift(_DATABASE_URL) == ()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only empty database migration test",
)
async def test_postgresql_upgrade_head_from_empty_database(db_setup):
    async with SessionLocal() as session:
        await session.execute(text("DROP SCHEMA public CASCADE"))
        await session.execute(text("CREATE SCHEMA public"))
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        revision_rows = await session.execute(text("SELECT version_num FROM alembic_version"))
        revisions = sorted(str(row[0]) for row in revision_rows.fetchall())
        assert revisions == [_HEAD_REVISION]


@pytest.mark.asyncio
@pytest.mark.skipif(
    (not _is_postgresql_database_url(_DATABASE_URL)) or (not _HAS_REVISION_REMAP),
    reason="PostgreSQL-only migration remap test",
)
async def test_postgresql_startup_migration_auto_remap_legacy_head(db_setup):
    await run_startup_migrations(_DATABASE_URL)
    await _omit_context_tables_from_historical_schema()

    async with SessionLocal() as session:
        await session.execute(
            text("UPDATE alembic_version SET version_num = :legacy"),
            {"legacy": "013_add_dashboard_settings_routing_strategy"},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        version_num = (await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))).scalar_one()
        assert str(version_num) == _HEAD_REVISION


@pytest.mark.asyncio
async def test_run_startup_migrations_drops_accounts_email_unique_with_non_cascade_fks(tmp_path):
    db_path = tmp_path / "legacy-no-cascade.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with session_factory() as session:
            await session.execute(text("PRAGMA foreign_keys=ON"))
            await session.execute(
                text(
                    """
                    CREATE TABLE accounts (
                        id VARCHAR NOT NULL PRIMARY KEY,
                        chatgpt_account_id VARCHAR,
                        email VARCHAR NOT NULL UNIQUE,
                        plan_type VARCHAR NOT NULL,
                        access_token_encrypted BLOB NOT NULL,
                        refresh_token_encrypted BLOB NOT NULL,
                        id_token_encrypted BLOB NOT NULL,
                        last_refresh DATETIME NOT NULL,
                        created_at DATETIME NOT NULL,
                        status VARCHAR(32) NOT NULL,
                        deactivation_reason TEXT,
                        reset_at INTEGER
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    CREATE TABLE usage_history (
                        id INTEGER PRIMARY KEY,
                        account_id VARCHAR NOT NULL REFERENCES accounts(id),
                        recorded_at DATETIME NOT NULL,
                        window VARCHAR,
                        used_percent FLOAT NOT NULL,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        reset_at INTEGER,
                        window_minutes INTEGER,
                        credits_has BOOLEAN,
                        credits_unlimited BOOLEAN,
                        credits_balance FLOAT
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    CREATE TABLE request_logs (
                        id INTEGER PRIMARY KEY,
                        account_id VARCHAR NOT NULL,
                        request_id VARCHAR NOT NULL,
                        requested_at DATETIME NOT NULL,
                        model VARCHAR NOT NULL,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        cached_input_tokens INTEGER,
                        reasoning_tokens INTEGER,
                        reasoning_effort VARCHAR,
                        latency_ms INTEGER,
                        status VARCHAR NOT NULL,
                        error_code VARCHAR,
                        error_message TEXT,
                        CONSTRAINT request_logs_account_id_fkey
                            FOREIGN KEY(account_id) REFERENCES accounts(id)
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    CREATE TABLE sticky_sessions (
                        key VARCHAR PRIMARY KEY,
                        account_id VARCHAR NOT NULL REFERENCES accounts(id),
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    CREATE TABLE dashboard_settings (
                        id INTEGER PRIMARY KEY,
                        sticky_threads_enabled BOOLEAN NOT NULL,
                        prefer_earlier_reset_accounts BOOLEAN NOT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO dashboard_settings (
                        id, sticky_threads_enabled, prefer_earlier_reset_accounts, created_at, updated_at
                    ) VALUES (1, 0, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00')
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, chatgpt_account_id, email, plan_type,
                        access_token_encrypted, refresh_token_encrypted, id_token_encrypted,
                        last_refresh, created_at, status, deactivation_reason, reset_at
                    )
                    VALUES (
                        'acc_legacy', 'chatgpt_legacy', 'legacy@example.com', 'plus',
                        x'01', x'02', x'03',
                        '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'active', NULL, NULL
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO usage_history (
                        id, account_id, recorded_at, window, used_percent,
                        input_tokens, output_tokens, reset_at, window_minutes,
                        credits_has, credits_unlimited, credits_balance
                    )
                    VALUES (
                        1, 'acc_legacy', '2026-01-01 00:00:00', 'hour', 0.2,
                        10, 20, NULL, 60, 1, 0, 50.0
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        id, account_id, request_id, requested_at, model, input_tokens, output_tokens,
                        cached_input_tokens, reasoning_tokens, reasoning_effort, latency_ms, status,
                        error_code, error_message
                    )
                    VALUES (
                        1, 'acc_legacy', 'req_1', '2026-01-01 00:00:00', 'gpt-4o', 10, 20,
                        0, 0, NULL, 100, 'ok', NULL, NULL
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO sticky_sessions (key, account_id, created_at, updated_at)
                    VALUES ('sticky_1', 'acc_legacy', '2026-01-01 00:00:00', '2026-01-01 00:00:00')
                    """
                )
            )
            await session.commit()

        result = await run_startup_migrations(db_url)
        assert result.current_revision == _HEAD_REVISION

        async with session_factory() as session:
            await session.execute(text("PRAGMA foreign_keys=ON"))
            dashboard_columns_rows = (await session.execute(text("PRAGMA table_info(dashboard_settings)"))).fetchall()
            dashboard_columns = {str(row[1]) for row in dashboard_columns_rows if len(row) > 1}
            dashboard_column_defaults = {str(row[1]): row[4] for row in dashboard_columns_rows if len(row) > 4}
            account_columns_rows = (await session.execute(text("PRAGMA table_info(accounts)"))).fetchall()
            account_columns = {str(row[1]) for row in account_columns_rows if len(row) > 1}
            api_key_columns_rows = (await session.execute(text("PRAGMA table_info(api_keys)"))).fetchall()
            api_key_columns = {str(row[1]) for row in api_key_columns_rows if len(row) > 1}
            api_key_column_defaults = {str(row[1]): row[4] for row in api_key_columns_rows if len(row) > 4}
            request_log_columns_rows = (await session.execute(text("PRAGMA table_info(request_logs)"))).fetchall()
            request_log_columns = {str(row[1]) for row in request_log_columns_rows if len(row) > 1}
            assert "deleted_at" in request_log_columns
            assert "transport" in request_log_columns
            assert "plan_type" in request_log_columns
            assert "source" in request_log_columns
            assert "archive_request_id" in request_log_columns
            assert "limit_warmup_enabled" in account_columns
            legacy_plan_type = (
                await session.execute(text("SELECT plan_type FROM request_logs WHERE id=1"))
            ).scalar_one()
            assert legacy_plan_type is None
            assert "limit_warmup_enabled" in dashboard_columns
            assert "limit_warmup_windows" in dashboard_columns
            assert "limit_warmup_model" in dashboard_columns
            assert "limit_warmup_prompt" in dashboard_columns
            assert "limit_warmup_cooldown_seconds" in dashboard_columns
            assert "limit_warmup_exhausted_threshold_percent" in dashboard_columns
            assert "limit_warmup_reset_threshold_percent" in dashboard_columns
            assert "limit_warmup_idle_threshold_percent" in dashboard_columns
            assert "limit_warmup_min_available_percent" in dashboard_columns
            legacy_threshold, active_threshold = (
                await session.execute(
                    text(
                        "SELECT limit_warmup_exhausted_threshold_percent, "
                        "limit_warmup_reset_threshold_percent "
                        "FROM dashboard_settings WHERE id=1"
                    )
                )
            ).one()
            assert legacy_threshold == 99.0
            assert active_threshold == 0.0
            idle_threshold = (
                await session.execute(
                    text("SELECT limit_warmup_idle_threshold_percent FROM dashboard_settings WHERE id=1")
                )
            ).scalar_one()
            assert idle_threshold == 1.0
            assert "hide_upstream_quota_from_api_keys" in dashboard_columns
            assert dashboard_column_defaults["hide_upstream_quota_from_api_keys"] in ("0", 0, False)
            assert "single_account_id" in dashboard_columns
            assert "limit_warmup_staggered_idle_enabled" in dashboard_columns
            assert "usage_sections" in api_key_columns
            assert api_key_column_defaults["usage_sections"] in (
                "'upstream_limits,account_pool_usage'",
                '"upstream_limits,account_pool_usage"',
                "upstream_limits,account_pool_usage",
            )
            if "routing_strategy" in dashboard_columns:
                routing_strategy = (
                    await session.execute(text("SELECT routing_strategy FROM dashboard_settings WHERE id=1"))
                ).scalar_one()
                assert routing_strategy == "capacity_weighted"
            assert "relative_availability_power" in dashboard_columns
            relative_availability_power = (
                await session.execute(text("SELECT relative_availability_power FROM dashboard_settings WHERE id=1"))
            ).scalar_one()
            assert relative_availability_power == 2.0
            assert "relative_availability_top_k" in dashboard_columns
            relative_availability_top_k = (
                await session.execute(text("SELECT relative_availability_top_k FROM dashboard_settings WHERE id=1"))
            ).scalar_one()
            assert relative_availability_top_k == 5
            assert "openai_cache_affinity_max_age_seconds" in dashboard_columns
            affinity_ttl = (
                await session.execute(
                    text("SELECT openai_cache_affinity_max_age_seconds FROM dashboard_settings WHERE id=1")
                )
            ).scalar_one()
            assert affinity_ttl == 1800
            assert "http_responses_session_bridge_prompt_cache_idle_ttl_seconds" in dashboard_columns
            http_responses_ttl = (
                await session.execute(
                    text(
                        "SELECT http_responses_session_bridge_prompt_cache_idle_ttl_seconds"
                        " FROM dashboard_settings WHERE id=1"
                    )
                )
            ).scalar_one()
            assert http_responses_ttl == 3600
            assert "http_responses_session_bridge_gateway_safe_mode" in dashboard_columns
            gateway_safe_mode = (
                await session.execute(
                    text("SELECT http_responses_session_bridge_gateway_safe_mode FROM dashboard_settings WHERE id=1")
                )
            ).scalar_one()
            assert gateway_safe_mode in (False, 0)
            assert "sticky_reallocation_budget_threshold_pct" in dashboard_columns
            assert "sticky_reallocation_primary_budget_threshold_pct" in dashboard_columns
            assert "sticky_reallocation_secondary_budget_threshold_pct" in dashboard_columns
            sticky_budget_threshold = (
                await session.execute(
                    text("SELECT sticky_reallocation_budget_threshold_pct FROM dashboard_settings WHERE id=1")
                )
            ).scalar_one()
            assert sticky_budget_threshold == 95.0
            sticky_primary_threshold, sticky_secondary_threshold = (
                await session.execute(
                    text(
                        "SELECT sticky_reallocation_primary_budget_threshold_pct, "
                        "sticky_reallocation_secondary_budget_threshold_pct "
                        "FROM dashboard_settings WHERE id=1"
                    )
                )
            ).one()
            assert sticky_primary_threshold == 95.0
            assert sticky_secondary_threshold == 95.0
            sticky_columns_rows = (await session.execute(text("PRAGMA table_info(sticky_sessions)"))).fetchall()
            sticky_columns = {str(row[1]) for row in sticky_columns_rows if len(row) > 1}
            assert "kind" in sticky_columns
            sticky_kind = (
                await session.execute(text("SELECT kind FROM sticky_sessions WHERE key='sticky_1'"))
            ).scalar_one()
            assert sticky_kind == "sticky_thread"
            await session.execute(
                text(
                    """
                    INSERT INTO sticky_sessions (key, account_id, kind, created_at, updated_at)
                    VALUES ('sticky_1', 'acc_legacy', 'prompt_cache', '2026-01-01 00:00:00', '2026-01-01 00:00:00')
                    """
                )
            )
            sticky_same_key_count = (
                await session.execute(text("SELECT COUNT(*) FROM sticky_sessions WHERE key='sticky_1'"))
            ).scalar_one()
            assert sticky_same_key_count == 2
            index_rows = (await session.execute(text("PRAGMA index_list(accounts)"))).fetchall()
            has_email_non_unique_index = False
            for row in index_rows:
                if len(row) < 3:
                    continue
                index_name = str(row[1])
                is_unique = bool(row[2])
                escaped_name = index_name.replace('"', '""')
                index_info_rows = (await session.execute(text(f'PRAGMA index_info("{escaped_name}")'))).fetchall()
                column_names = [str(info[2]) for info in index_info_rows if len(info) > 2]
                if column_names == ["email"] and not is_unique:
                    has_email_non_unique_index = True
                    break
            assert has_email_non_unique_index
            usage_index_rows = (await session.execute(text("PRAGMA index_list(usage_history)"))).fetchall()
            usage_index_names = {str(row[1]) for row in usage_index_rows if len(row) > 1}
            assert "idx_usage_window_account_latest" in usage_index_names
            assert "idx_usage_window_account_time" in usage_index_names
            request_log_index_rows = (await session.execute(text("PRAGMA index_list(request_logs)"))).fetchall()
            request_log_index_names = {str(row[1]) for row in request_log_index_rows if len(row) > 1}
            assert "idx_logs_requested_at_id" in request_log_index_names
            assert "idx_logs_deleted_at_requested_at_id" in request_log_index_names
            assert "idx_logs_requested_at_model_tier" in request_log_index_names
            assert "idx_logs_model_effort_time" in request_log_index_names
            assert "idx_logs_status_error_time" in request_log_index_names
            assert "idx_logs_api_key_time" in request_log_index_names
            assert "idx_logs_source_requested_at" in request_log_index_names
            assert "idx_logs_live_api_key" in request_log_index_names
            assert "idx_logs_live_model_effort" in request_log_index_names
            assert "idx_logs_live_status_error" in request_log_index_names
            warmup_table_exists = (
                await session.execute(
                    text("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='account_limit_warmups'")
                )
            ).scalar_one()
            assert warmup_table_exists == 1
            warmup_index_rows = (await session.execute(text("PRAGMA index_list(account_limit_warmups)"))).fetchall()
            warmup_index_names = {str(row[1]) for row in warmup_index_rows if len(row) > 1}
            assert "idx_account_limit_warmups_account_attempted" in warmup_index_names
            assert "idx_account_limit_warmups_status_attempted" in warmup_index_names
            request_log_fk_rows = (await session.execute(text("PRAGMA foreign_key_list(request_logs)"))).fetchall()
            request_log_fk_actions = {
                (str(row[2]).lower(), str(row[3]).lower(), str(row[4]).lower(), str(row[6]).lower())
                for row in request_log_fk_rows
                if len(row) > 6
            }
            assert ("accounts", "account_id", "id", "set null") in request_log_fk_actions
            api_key_index_rows = (await session.execute(text("PRAGMA index_list(api_keys)"))).fetchall()
            api_key_index_names = {str(row[1]) for row in api_key_index_rows if len(row) > 1}
            assert "idx_api_keys_name" in api_key_index_names

            await session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, chatgpt_account_id, codex_installation_id, email, plan_type,
                        access_token_encrypted, refresh_token_encrypted, id_token_encrypted,
                        last_refresh, created_at, status, deactivation_reason, reset_at
                    )
                    VALUES (
                        'acc_legacy_2', 'chatgpt_legacy_2', 'legacy-installation-2', 'legacy@example.com', 'team',
                        x'11', x'12', x'13',
                        '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'active', NULL, NULL
                    )
                    """
                )
            )
            usage_count = (
                await session.execute(text("SELECT COUNT(*) FROM usage_history WHERE account_id='acc_legacy'"))
            ).scalar_one()
            logs_count = (
                await session.execute(text("SELECT COUNT(*) FROM request_logs WHERE account_id='acc_legacy'"))
            ).scalar_one()
            sticky_count = (
                await session.execute(text("SELECT COUNT(*) FROM sticky_sessions WHERE account_id='acc_legacy'"))
            ).scalar_one()
            await session.commit()

            assert usage_count == 1
            assert logs_count == 1
            assert sticky_count == 2

            await session.execute(text("DELETE FROM usage_history WHERE account_id='acc_legacy'"))
            await session.execute(text("DELETE FROM sticky_sessions WHERE account_id='acc_legacy'"))
            await session.execute(text("DELETE FROM accounts WHERE id='acc_legacy'"))
            await session.commit()

            remaining_log = (
                await session.execute(text("SELECT account_id, deleted_at FROM request_logs WHERE id=1"))
            ).one()
            assert remaining_log[0] is None
            assert remaining_log[1] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dashboard_settings_default_flip_migration_does_not_infer_intent_from_updated_at(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-settings-defaults.sqlite'}"
    base_revision = "20260408_010000_merge_import_without_overwrite_and_assignment_heads"

    await to_thread.run_sync(lambda: run_upgrade(db_url, base_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET sticky_threads_enabled = 0,
                        prefer_earlier_reset_accounts = 0,
                        password_hash = 'bcrypt$demo',
                        updated_at = '2026-02-01 00:00:00'
                    WHERE id = 1
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(
            lambda: run_upgrade(
                db_url,
                "20260409_000000_switch_sticky_threads_and_prefer_earlier_reset_defaults_to_true",
                bootstrap_legacy=False,
            )
        )

        async with session_factory() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT sticky_threads_enabled, prefer_earlier_reset_accounts
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()
            assert row[0] in (False, 0)
            assert row[1] in (False, 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dashboard_settings_default_flip_migration_updates_fresh_seeded_row(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-settings-defaults-fresh.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260409_000000_switch_sticky_threads_and_prefer_earlier_reset_defaults_to_true",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT sticky_threads_enabled, prefer_earlier_reset_accounts
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()
            assert row[0] in (True, 1)
            assert row[1] in (True, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_fresh_database_bootstrap_ignores_removed_cache_affinity_env_var(tmp_path, monkeypatch):
    # CODEX_LB_OPENAI_CACHE_AFFINITY_MAX_AGE_SECONDS was removed from Settings
    # (remove-dead-env-settings); startup warns that it is ignored, so the
    # migration chain that seeds the singleton row on a fresh database must not
    # honour it either. The column default is 1800 (20260319_100937).
    monkeypatch.setenv("CODEX_LB_OPENAI_CACHE_AFFINITY_MAX_AGE_SECONDS", "64")
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'removed-affinity-env.sqlite'}"

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as connection:
            affinity_ttl = (
                await connection.execute(
                    text("SELECT openai_cache_affinity_max_age_seconds FROM dashboard_settings WHERE id = 1")
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert affinity_ttl == 1800


@pytest.mark.asyncio
async def test_dashboard_settings_default_flip_migration_updates_pristine_fresh_db_upgraded_in_steps(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-settings-defaults-staged-fresh.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260408_010000_merge_import_without_overwrite_and_assignment_heads",
            bootstrap_legacy=True,
        )
    )

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT sticky_threads_enabled, prefer_earlier_reset_accounts
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()
            assert row[0] in (True, 1)
            assert row[1] in (True, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_threshold", "initial_version", "was_updated", "expected_threshold"),
    [
        (99.0, 1, False, 0.0),
        (99.0, 1, True, 0.0),
        (99.0, 2, False, 0.0),
        (50.0, 2, False, 0.0),
    ],
)
async def test_limit_warmup_threshold_migration_adds_active_column_without_mutating_legacy(
    tmp_path,
    initial_threshold: float,
    initial_version: int,
    was_updated: bool,
    expected_threshold: float,
):
    db_filename = f"limit-warmup-threshold-{initial_threshold}-v{initial_version}-u{was_updated}.sqlite"
    db_url = f"sqlite+aiosqlite:///{tmp_path / db_filename}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_exhausted_threshold_percent = :initial_threshold,
                        version = :initial_version
                    WHERE id = 1
                    """
                ),
                {
                    "initial_threshold": initial_threshold,
                    "initial_version": initial_version,
                },
            )
            if was_updated:
                await session.execute(
                    text(
                        """
                        UPDATE dashboard_settings
                        SET updated_at = '2099-01-01 00:00:00'
                        WHERE id = 1
                        """
                    )
                )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        async with session_factory() as session:
            legacy_value, active_value = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_exhausted_threshold_percent,
                               limit_warmup_reset_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()
            assert legacy_value == initial_threshold
            assert active_value == expected_threshold

            columns = (await session.execute(text("PRAGMA table_info(dashboard_settings)"))).all()
            legacy_column = next(row for row in columns if row[1] == "limit_warmup_exhausted_threshold_percent")
            active_column = next(row for row in columns if row[1] == "limit_warmup_reset_threshold_percent")
            assert legacy_column[4] in ("99.0", "99")
            assert active_column[4] in ("0.0", "0")

        from alembic import command

        from app.db.migrate import _build_alembic_config

        compatibility_revision = "20261212_000000_stage_limit_warmup_zero_compat"
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), compatibility_revision))

        async with session_factory() as session:
            legacy_value = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_exhausted_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).scalar_one()
            assert legacy_value == initial_threshold

            columns = (await session.execute(text("PRAGMA table_info(dashboard_settings)"))).all()
            column_names = {row[1] for row in columns}
            legacy_column = next(row for row in columns if row[1] == "limit_warmup_exhausted_threshold_percent")
            assert "limit_warmup_reset_threshold_percent" in column_names
            assert legacy_column[4] in ("99.0", "99")
            active_column = next(row for row in columns if row[1] == "limit_warmup_reset_threshold_percent")
            assert active_column[3] == 0
            assert active_column[4] is None

        await to_thread.run_sync(lambda: command.upgrade(_build_alembic_config(db_url), "head"))

        async with session_factory() as session:
            legacy_value, active_value = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_exhausted_threshold_percent,
                               limit_warmup_reset_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()
            assert legacy_value == initial_threshold
            assert active_value == expected_threshold
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("updated_legacy_threshold", [75.0, 99.0])
async def test_limit_warmup_threshold_migration_does_not_sync_legacy_writes(
    tmp_path,
    updated_legacy_threshold: float,
):
    db_url = f"sqlite+aiosqlite:///{tmp_path / f'limit-warmup-legacy-write-{updated_legacy_threshold}.sqlite'}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_exhausted_threshold_percent = 50.0,
                        version = 2
                    WHERE id = 1
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_exhausted_threshold_percent = :updated_threshold,
                        version = version + 1
                    WHERE id = 1
                    """
                ),
                {"updated_threshold": updated_legacy_threshold},
            )
            await session.commit()

            active_threshold = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_reset_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).scalar_one()

        assert active_threshold == 0.0

        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_exhausted_threshold_percent = 99.0,
                        limit_warmup_reset_threshold_percent = 0.0,
                        version = version + 1
                    WHERE id = 1
                    """
                )
            )
            await session.commit()

            dual_write_values = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_exhausted_threshold_percent,
                               limit_warmup_reset_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).one()

        assert dual_write_values == (99.0, 0.0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active_threshold", "expected_legacy_threshold"),
    [(0.0, 50.0), (37.5, 50.0)],
)
async def test_limit_warmup_threshold_downgrade_restores_compatibility_shape(
    tmp_path,
    active_threshold: float,
    expected_legacy_threshold: float,
):
    db_url = f"sqlite+aiosqlite:///{tmp_path / f'limit-warmup-downgrade-{active_threshold}.sqlite'}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"
    compatibility_revision = "20261212_000000_stage_limit_warmup_zero_compat"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_exhausted_threshold_percent = 50.0,
                        version = 2
                    WHERE id = 1
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET limit_warmup_reset_threshold_percent = :active_threshold
                    WHERE id = 1
                    """
                ),
                {"active_threshold": active_threshold},
            )
            await session.commit()

        from alembic import command

        from app.db.migrate import _build_alembic_config

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), compatibility_revision))

        async with session_factory() as session:
            legacy_threshold = (
                await session.execute(
                    text(
                        """
                        SELECT limit_warmup_exhausted_threshold_percent
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).scalar_one()

        assert legacy_threshold == expected_legacy_threshold

        async with session_factory() as session:
            active_threshold_after_downgrade = (
                await session.execute(
                    text("SELECT limit_warmup_reset_threshold_percent FROM dashboard_settings WHERE id = 1")
                )
            ).scalar_one()
        assert active_threshold_after_downgrade == active_threshold
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_ttl_seconds", "expected_ttl_seconds"),
    [
        (REMOTE_DASHBOARD_SESSION_TTL_SECONDS, DEFAULT_DASHBOARD_SESSION_TTL_SECONDS),
        (7200, 7200),
    ],
)
async def test_dashboard_session_ttl_migration_updates_only_legacy_default(
    tmp_path,
    initial_ttl_seconds: int,
    expected_ttl_seconds: int,
):
    db_url = f"sqlite+aiosqlite:///{tmp_path / f'dashboard-session-ttl-{initial_ttl_seconds}.sqlite'}"
    parent_revision = "20260701_000000_add_weekly_pace_smoothing_minutes"
    target_revision = "20260705_000000_harden_dashboard_session_ttl"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE dashboard_settings
                    SET dashboard_session_ttl_seconds = :initial_ttl_seconds
                    WHERE id = 1
                    """
                ),
                {"initial_ttl_seconds": initial_ttl_seconds},
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, target_revision, bootstrap_legacy=False))

        async with session_factory() as session:
            ttl_seconds = (
                await session.execute(
                    text(
                        """
                        SELECT dashboard_session_ttl_seconds
                        FROM dashboard_settings
                        WHERE id = 1
                        """
                    )
                )
            ).scalar_one()
            assert ttl_seconds == expected_ttl_seconds
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_free_account_monthly_migration_renames_only_free_usage_windows(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'free-monthly-migration.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260604_000000_add_reauth_required_account_status",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, email, plan_type,
                        access_token_encrypted, refresh_token_encrypted, id_token_encrypted,
                        last_refresh, status
                    )
                    VALUES
                      ('acc_free_monthly_migration', 'free-monthly@example.com', 'free',
                       x'01', x'02', x'03', '2026-01-01 00:00:00', 'active'),
                      ('acc_paid_monthly_migration', 'paid-monthly@example.com', 'plus',
                       x'04', x'05', x'06', '2026-01-01 00:00:00', 'active')
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO usage_history (account_id, recorded_at, window, used_percent)
                    VALUES
                      ('acc_free_monthly_migration', CURRENT_TIMESTAMP, 'primary', 10.0),
                      ('acc_free_monthly_migration', CURRENT_TIMESTAMP, 'secondary', 20.0),
                      ('acc_free_monthly_migration', CURRENT_TIMESTAMP, NULL, 25.0),
                      ('acc_paid_monthly_migration', CURRENT_TIMESTAMP, 'primary', 30.0),
                      ('acc_paid_monthly_migration', CURRENT_TIMESTAMP, 'secondary', 40.0),
                      ('acc_paid_monthly_migration', CURRENT_TIMESTAMP, NULL, 45.0)
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        async with session_factory() as session:
            free_windows = [
                row[0]
                for row in (
                    await session.execute(
                        text("SELECT window FROM usage_history WHERE account_id = :account_id ORDER BY id"),
                        {"account_id": "acc_free_monthly_migration"},
                    )
                ).all()
            ]
            paid_windows = [
                row[0]
                for row in (
                    await session.execute(
                        text("SELECT window FROM usage_history WHERE account_id = :account_id ORDER BY id"),
                        {"account_id": "acc_paid_monthly_migration"},
                    )
                ).all()
            ]
    finally:
        await engine.dispose()

    assert free_windows == ["old-primary", "old-secondary", "old-primary"]
    assert paid_windows == ["primary", "secondary", None]


@pytest.mark.asyncio
async def test_claude_sidecar_cost_backfill_migration_populates_cost(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-sidecar-cost-backfill.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260611_010000_add_claude_sidecar_usage_estimates",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, request_kind
                    )
                    VALUES
                      (NULL, 'req_sidecar_1', '2026-06-10 00:00:00', 'cp-claude-fable-5', 'claude_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_sidecar_2', '2026-06-10 00:01:00', 'cp_claude-fable-5', 'claude_sidecar',
                       2000000, 0, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_sidecar_unknown', '2026-06-10 00:02:00', 'cp-unknown-model', 'claude_sidecar',
                       1000, 1000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_openai', '2026-06-10 00:03:00', 'gpt-5.2', NULL,
                       1000, 1000, 0, 0, 100, 'success', 1.23, 'normal')
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(
            lambda: run_upgrade(
                db_url,
                "20260611_020000_backfill_claude_sidecar_request_log_costs",
                bootstrap_legacy=False,
            )
        )

        async with session_factory() as session:
            rows = (
                await session.execute(text("SELECT request_id, cost_usd FROM request_logs ORDER BY request_id"))
            ).all()
    finally:
        await engine.dispose()

    costs = {row[0]: row[1] for row in rows}
    # Fable 5: $10/M input + $50/M output
    assert costs["req_sidecar_1"] == pytest.approx(60.0)
    assert costs["req_sidecar_2"] == pytest.approx(20.0)
    assert costs["req_sidecar_unknown"] is None
    assert costs["req_openai"] == pytest.approx(1.23)


@pytest.mark.asyncio
async def test_claude_opus_5_sonnet_5_cost_backfill_migration_populates_cost(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-opus-5-cost-backfill.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260727_000000_merge_fork_and_upstream_1_22_heads",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO api_keys (
                        id, name, key_hash, key_prefix, is_active, created_at
                    )
                    VALUES (
                        'key_opus5', 'opus5', 'hash_opus5', 'sk-opus5', 1,
                        '2026-08-01 00:00:00'
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO api_key_usage_rollups (
                        api_key_id, request_count, input_tokens, output_tokens,
                        cached_input_tokens, total_cost_usd
                    )
                    VALUES ('key_opus5', 4, 4000000, 4000000, 0, 90.0)
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, api_key_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, request_kind
                    )
                    VALUES
                      (NULL, 'key_opus5', 'req_opus_5', '2026-08-17 00:00:00', 'cc/claude-opus-5',
                       'claude_sidecar', 1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'key_opus5', 'req_sonnet_5', '2026-08-17 00:01:00', 'cc/claude-sonnet-5',
                       'claude_sidecar', 1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'key_opus5', 'req_opus_5_cached', '2026-08-17 18:00:00', 'cc/claude-opus-5',
                       'claude_sidecar', 1000000, 1000000, 500000, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'key_opus5', 'req_sidecar_unknown', '2026-08-17 00:03:00',
                       'cc/claude-mystery-99', 'claude_sidecar', 1000, 1000, 0, 0, 100,
                       'success', NULL, 'normal'),
                      (NULL, 'key_opus5', 'req_fable_existing', '2026-08-17 00:04:00',
                       'cc/claude-fable-5', 'claude_sidecar', 1000000, 1000000, 0, 0, 100,
                       'success', 60.0, 'normal'),
                      (NULL, 'key_opus5', 'req_opus_5_priced', '2026-08-17 00:05:00',
                       'cc/claude-opus-5', 'claude_sidecar', 1000000, 1000000, 0, 0, 100,
                       'success', 30.0, 'normal')
                    """
                )
            )
            await session.commit()
            await session.execute(text("UPDATE account_usage_rollup_state SET folded_through = '2026-08-17 12:00:00'"))
            await session.commit()

        await to_thread.run_sync(
            lambda: run_upgrade(
                db_url,
                "20260818_000000_backfill_claude_opus_5_sonnet_5_costs",
                bootstrap_legacy=False,
            )
        )

        async with session_factory() as session:
            rows = (
                await session.execute(text("SELECT request_id, cost_usd FROM request_logs ORDER BY request_id"))
            ).all()
            watermark = (
                await session.execute(text("SELECT folded_through FROM account_usage_rollup_state"))
            ).scalar_one()
            key_rollup_cost = (
                await session.execute(
                    text("SELECT total_cost_usd FROM api_key_usage_rollups WHERE api_key_id = 'key_opus5'")
                )
            ).scalar_one()
            rollup_row_count = (await session.execute(text("SELECT COUNT(*) FROM api_key_usage_rollups"))).scalar_one()
    finally:
        await engine.dispose()

    costs = {row[0]: row[1] for row in rows}
    # Opus 5: $5/M input + $25/M output
    assert costs["req_opus_5"] == pytest.approx(30.0)
    # Sonnet 5: $2/M input + $10/M output
    assert costs["req_sonnet_5"] == pytest.approx(12.0)
    # Opus 5 with 500k cache hits: $2.50 uncached + $0.25 cached + $25 output
    assert costs["req_opus_5_cached"] == pytest.approx(27.75)
    assert costs["req_sidecar_unknown"] is None
    assert costs["req_fable_existing"] == pytest.approx(60.0)
    assert costs["req_opus_5_priced"] == pytest.approx(30.0)
    assert str(watermark).startswith("2026-08-17 12:00:00")
    # Folded NULL opus ($30) + sonnet ($12) added to fable $60 + already-priced
    # opus $30. Live-tail cached opus and already-priced opus must not be added.
    assert key_rollup_cost == pytest.approx(132.0)
    assert rollup_row_count == 1


@pytest.mark.asyncio
async def test_gpt_6_astra_cost_backfill_migration_populates_cost(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'gpt-6-astra-cost-backfill.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260903_000000_merge_fork_and_upstream_1_24_heads",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO api_keys (
                        id, name, key_hash, key_prefix, is_active, created_at
                    )
                    VALUES (
                        'key_astra', 'astra', 'hash_astra', 'sk-astra', 1,
                        '2026-09-01 00:00:00'
                    )
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO api_key_usage_rollups (
                        api_key_id, request_count, input_tokens, output_tokens,
                        cached_input_tokens, total_cost_usd
                    )
                    VALUES ('key_astra', 2, 2000000, 2000000, 0, 60.0)
                    """
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, api_key_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, request_kind
                    )
                    VALUES
                      (NULL, 'key_astra', 'req_astra', '2026-09-08 00:00:00', 'gpt-6-astra',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'key_astra', 'req_astra_prefixed', '2026-09-08 00:01:00',
                       'openai/gpt-6-astra', NULL, 200000, 1000000, 0, 0, 100,
                       'success', NULL, 'normal'),
                      (NULL, 'key_astra', 'req_astra_cached', '2026-09-08 18:00:00',
                       'gpt-6-astra', NULL, 200000, 1000000, 100000, 0, 100,
                       'success', NULL, 'normal'),
                      (NULL, 'key_astra', 'req_astra_unknown', '2026-09-08 00:03:00',
                       'gpt-6-not-a-real-model', NULL, 1000, 1000, 0, 0, 100,
                       'success', NULL, 'normal'),
                      (NULL, 'key_astra', 'req_sol_existing', '2026-09-08 00:04:00',
                       'gpt-5.6-sol', NULL, 1000000, 1000000, 0, 0, 100,
                       'success', 35.0, 'normal'),
                      (NULL, 'key_astra', 'req_astra_priced', '2026-09-08 00:05:00',
                       'gpt-6-astra', NULL, 1000000, 1000000, 0, 0, 100,
                       'success', 60.0, 'normal')
                    """
                )
            )
            await session.commit()
            await session.execute(text("UPDATE account_usage_rollup_state SET folded_through = '2026-09-08 12:00:00'"))
            await session.commit()

        await to_thread.run_sync(
            lambda: run_upgrade(
                db_url,
                "20260909_000000_backfill_gpt_6_astra_costs",
                bootstrap_legacy=False,
            )
        )

        async with session_factory() as session:
            rows = (
                await session.execute(
                    text("SELECT request_id, cost_usd, cost_source FROM request_logs ORDER BY request_id")
                )
            ).all()
            watermark = (
                await session.execute(text("SELECT folded_through FROM account_usage_rollup_state"))
            ).scalar_one()
            key_rollup_cost = (
                await session.execute(
                    text("SELECT total_cost_usd FROM api_key_usage_rollups WHERE api_key_id = 'key_astra'")
                )
            ).scalar_one()
            rollup_row_count = (await session.execute(text("SELECT COUNT(*) FROM api_key_usage_rollups"))).scalar_one()
    finally:
        await engine.dispose()

    costs = {row[0]: row[1] for row in rows}
    sources = {row[0]: row[2] for row in rows}
    # Astra short-context: $10/M input + $50/M output
    assert costs["req_astra"] == pytest.approx(52.0)
    assert sources["req_astra"] == "static_table"
    assert costs["req_astra_prefixed"] == pytest.approx(52.0)
    assert sources["req_astra_prefixed"] == "static_table"
    # 100k cache hits: $1 uncached + $0.10 cached + $50 output
    assert costs["req_astra_cached"] == pytest.approx(51.1)
    assert costs["req_astra_unknown"] is None
    assert sources["req_astra_unknown"] is None
    assert costs["req_sol_existing"] == pytest.approx(35.0)
    assert costs["req_astra_priced"] == pytest.approx(60.0)
    assert str(watermark).startswith("2026-09-08 12:00:00")
    # Folded NULL astra ($52) + prefixed ($52) added to already-priced $60.
    # Live-tail cached astra and already-priced astra must not be added.
    assert key_rollup_cost == pytest.approx(164.0)
    assert rollup_row_count == 1


def test_gpt_6_sol_luna_backfill_prefilter_lowers_model_for_postgres() -> None:
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    migration = importlib.import_module("app.db.alembic.versions.20260922_000000_backfill_gpt_6_sol_luna_costs")
    request_logs = sa.table("request_logs", sa.column("model", sa.String()))
    compiled = str(
        migration._model_match(request_logs).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "lower(request_logs.model)" in compiled


@pytest.mark.asyncio
async def test_gpt_6_sol_luna_cost_backfill_migration_populates_cost(tmp_path):
    """NULL Sol and Luna rows gain list-price cost. Lookalikes, external prices, and rollup watermarks stay put."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'gpt-6-sol-luna-cost-backfill.sqlite'}"
    parent_revision = "20260919_000000_add_openai_compat_endpoints"
    revision = "20260922_000000_backfill_gpt_6_sol_luna_costs"
    watermark = "2026-09-22 12:00:00"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at)"
                    " VALUES ('key_sol', 'sol', 'hash_sol', 'sk-sol', 1, '2026-09-22 00:00:00')"
                )
            )
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, api_key_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, cost_source, price_status, request_kind
                    )
                    VALUES
                      ('acc_sol', 'key_sol', 'req_sol', '2026-09-22 00:00:00', 'gpt-6-sol',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_sol_upper', '2026-09-22 00:00:30', 'GPT-6-SOL-20260922',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_luna', '2026-09-22 00:01:00', 'gpt-6-luna',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_sol_prefixed', '2026-09-22 00:02:00', 'openai/gpt-6-sol',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_dup', '2026-09-22 00:03:00', 'gpt-6-sol',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_dup', '2026-09-22 00:03:00', 'gpt-6-sol',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', 10.4, 'static_table', NULL, 'normal'),
                      (NULL, 'key_sol', 'req_sol_cached', '2026-09-22 18:00:00', 'gpt-6-sol',
                       NULL, 200000, 1000000, 100000, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_unknown', '2026-09-22 00:04:00', 'gpt-6-not-a-real-model',
                       NULL, 1000, 1000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_sol_pro', '2026-09-22 00:04:30', 'gpt-6-sol-pro',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_unrelated_luna', '2026-09-22 00:04:45', 'unrelated/gpt-6-luna',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_old_luna', '2026-09-22 00:05:00', 'gpt-5.6-luna',
                       NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_priced', '2026-09-22 00:06:00', 'gpt-6-luna',
                       NULL, 1000, 1000, 0, 0, 100, 'success', 1.0, NULL, NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_billed', '2026-09-22 00:07:00', 'openai/gpt-6-sol',
                       'openrouter', 200000, 1000000, 0, 0, 100, 'success', NULL, 'upstream_billed', NULL, 'normal'),
                      ('acc_sol', 'key_sol', 'req_pending', '2026-09-22 00:08:00', 'gpt-6-luna',
                       'openrouter', 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, 'pending', 'normal')
                    """
                )
            )
            await session.execute(
                text(
                    "INSERT INTO account_usage_rollups (account_id, request_count, input_tokens,"
                    " output_tokens, cached_input_tokens, total_cost_usd)"
                    " VALUES ('acc_sol', 2, 0, 0, 0, 11.4)"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO api_key_usage_rollups (api_key_id, request_count, input_tokens,"
                    " output_tokens, cached_input_tokens, total_cost_usd)"
                    " VALUES ('key_sol', 2, 0, 0, 0, 11.4)"
                )
            )
            await session.commit()
            await session.execute(
                text(
                    "UPDATE account_usage_rollup_state SET folded_through = :wm,"
                    " hourly_folded_through = :wm, conversation_folded_through = :wm,"
                    " upgrade_repair_from = NULL"
                ),
                {"wm": watermark},
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))

        async def _snapshot():
            async with session_factory() as session:
                rows = (
                    await session.execute(
                        text("SELECT request_id, cost_usd, cost_source, price_status FROM request_logs ORDER BY id")
                    )
                ).all()
                state = (
                    await session.execute(
                        text(
                            "SELECT folded_through, hourly_folded_through, upgrade_repair_from"
                            " FROM account_usage_rollup_state"
                        )
                    )
                ).one()
                account_total = (
                    await session.execute(
                        text("SELECT total_cost_usd FROM account_usage_rollups WHERE account_id = 'acc_sol'")
                    )
                ).scalar_one()
                key_total = (
                    await session.execute(
                        text("SELECT total_cost_usd FROM api_key_usage_rollups WHERE api_key_id = 'key_sol'")
                    )
                ).scalar_one()
            costs = {row[0]: row[1] for row in rows}
            sources = {row[0]: row[2] for row in rows}
            statuses = {row[0]: row[3] for row in rows}
            dup_costs = [row[1] for row in rows if row[0] == "req_dup"]
            return costs, sources, statuses, state, float(account_total), float(key_total), dup_costs

        costs, sources, statuses, state, account_total, key_total, dup_costs = await _snapshot()
        assert costs["req_sol"] == pytest.approx(10.4)
        assert sources["req_sol"] == "static_table"
        assert costs["req_sol_upper"] == pytest.approx(10.4)
        assert sources["req_sol_upper"] == "static_table"
        assert costs["req_luna"] == pytest.approx(0.52)
        assert sources["req_luna"] == "static_table"
        assert costs["req_sol_prefixed"] == pytest.approx(10.4)
        assert len(dup_costs) == 2
        assert dup_costs[0] == pytest.approx(10.4)
        assert dup_costs[1] == pytest.approx(10.4)
        assert costs["req_sol_cached"] == pytest.approx(10.22)
        assert costs["req_unknown"] is None
        assert costs["req_sol_pro"] is None
        assert sources["req_sol_pro"] is None
        assert costs["req_unrelated_luna"] is None
        assert costs["req_old_luna"] is None
        assert costs["req_priced"] == pytest.approx(1.0)
        assert costs["req_billed"] is None
        assert sources["req_billed"] == "upstream_billed"
        assert costs["req_pending"] is None
        assert statuses["req_pending"] == "pending"
        assert str(state[0]).startswith(watermark)
        assert str(state[1]).startswith(watermark)
        assert str(state[2]).startswith("2026-09-22 00:00:00")
        # Folded new costs: sol 10.4 + uppercase sol 10.4 + luna 0.52 + prefixed 10.4.
        # The duplicate lower id is repriced but is not the group's max(id), so the
        # account rollup does not gain it. The API-key rollup does.
        assert account_total == pytest.approx(11.4 + 10.4 + 10.4 + 0.52 + 10.4)
        assert key_total == pytest.approx(11.4 + 10.4 + 10.4 + 0.52 + 10.4 + 10.4)

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        after_downgrade = await _snapshot()
        assert after_downgrade[0] == costs
        assert after_downgrade[4] == pytest.approx(account_total)
        assert after_downgrade[5] == pytest.approx(key_total)

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        after_rerun = await _snapshot()
        assert after_rerun[0]["req_sol"] == pytest.approx(10.4)
        assert after_rerun[4] == pytest.approx(account_total)
        assert after_rerun[5] == pytest.approx(key_total)
    finally:
        await engine.dispose()


_CACHE_READ_PARENT = "20260928_000000_pin_claude_sonnet_5_5_full_model"
_CACHE_READ_REVISION = "20261003_000000_price_external_cache_reads"
_CACHE_READ_WATERMARK = "2026-09-21 00:00:00"
_ROLLUP_SENTINEL = "\x1f"
# Per-request (input, cached input, output) tokens. Opus 5.5 is 4/20 per 1M with
# cache reads at 0.2: 0.42 at the full input rate, 0.078 at the published one.
# Opus 5 is 5/25 with cache reads at 0.5: 1.05 full, 0.24 published.
_OPUS_5_5_SHAPE = (100_000, 90_000, 1_000)
_OPUS_5_SHAPE = (200_000, 180_000, 2_000)
_CACHE_READ_LOG_INSERT = (
    "INSERT INTO request_logs (account_id, api_key_id, request_id, requested_at, model, source,"
    " input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, latency_ms, status,"
    " cost_usd, cost_source, request_kind, deleted_at)"
    " VALUES (:account_id, :api_key_id, :request_id, :requested_at, :model, :source, :input_tokens,"
    " :output_tokens, :cached_input_tokens, 0, 100, 'success', :cost_usd, :cost_source, :request_kind,"
    " :deleted_at)"
)
_CACHE_READ_HOURLY_INSERT = (
    "INSERT INTO request_usage_hourly_rollups (bucket_epoch, account_id, api_key_id, model, service_tier,"
    " request_kind, is_deleted, request_count, error_count, input_tokens, output_tokens,"
    " output_or_reasoning_tokens, cached_input_tokens, cached_input_tokens_clamped, cost_usd, cost_count)"
    " VALUES (:epoch, :sentinel, 'key_p', :model, :sentinel, 'normal', 0, :request_count, 0, :input_tokens,"
    " :output_tokens, :output_tokens, :cached_input_tokens, :cached_input_tokens, :cost_usd, :request_count)"
)
_CACHE_READ_QUARTER_INSERT = (
    "INSERT INTO request_demand_quarter_rollups (slot_epoch, account_id, api_key_id, model, reasoning_effort,"
    " request_kind, status, is_deleted, request_count, input_tokens, output_or_reasoning_tokens,"
    " cached_input_tokens, cost_usd)"
    " VALUES (:epoch, :sentinel, 'key_p', :model, :sentinel, 'normal', 'success', 0, :request_count,"
    " :input_tokens, :output_tokens, :cached_input_tokens, :cost_usd)"
)
# Seeding outcome per ``provider model`` record.
_CACHE_READ_SEEDED_RATES: dict[str, float | None] = {
    "cliproxy cc/claude-opus-5-5": 0.2,
    "cliproxy cc/claude-opus-5": 0.5,
    "cliproxy cc/claude-sonnet-5": 0.2,
    "cliproxy cc/claude-opus-4-8": None,
    "openai_compat:ep1 cc/claude-sonnet-5": None,
    "cliproxy cc/claude-opus-5-1": None,
}


def _cache_read_epoch(clock: str) -> int:
    """Epoch seconds of ``HH:MM`` on 2026-09-20, naive UTC like the rollup tables."""

    return int((datetime.fromisoformat(f"2026-09-20 {clock}:00") - datetime(1970, 1, 1)).total_seconds())


def _cache_read_clock(epoch: int) -> str:
    return (datetime(1970, 1, 1) + timedelta(seconds=epoch)).strftime("%H:%M")


def _cache_read_log(
    request_id: str,
    requested_at: str,
    cost_usd: float,
    *,
    model: str = "cc/claude-opus-5-5",
    shape: tuple[int, int, int | None] = _OPUS_5_5_SHAPE,
    account_id: str | None = None,
    api_key_id: str = "key_b",
    source: str = "claude_sidecar",
    cost_source: str = "catalog_calculated",
    request_kind: str = "normal",
    deleted_at: str | None = None,
) -> dict[str, object]:
    input_tokens, cached_input_tokens, output_tokens = shape
    return {
        "account_id": account_id,
        "api_key_id": api_key_id,
        "request_id": request_id,
        "requested_at": requested_at,
        "model": model,
        "source": source,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cost_usd": cost_usd,
        "cost_source": cost_source,
        "request_kind": request_kind,
        "deleted_at": deleted_at,
    }


def _cache_read_bucket(
    clock: str,
    requests: int,
    cost_usd: float,
    *,
    model: str = "cc/claude-opus-5-5",
    shape: tuple[int, int, int] = _OPUS_5_5_SHAPE,
) -> dict[str, object]:
    """Bind values for ``_CACHE_READ_HOURLY_INSERT`` or ``_CACHE_READ_QUARTER_INSERT``.

    Each of ``requests`` carries ``shape`` tokens and was priced.
    """

    input_tokens, cached_input_tokens, output_tokens = shape
    return {
        "epoch": _cache_read_epoch(clock),
        "model": model,
        "sentinel": _ROLLUP_SENTINEL,
        "request_count": requests,
        "input_tokens": input_tokens * requests,
        "output_tokens": output_tokens * requests,
        "cached_input_tokens": cached_input_tokens * requests,
        "cost_usd": cost_usd,
    }


async def _seed_cache_read_prices(session) -> None:
    columns = ("provider", "model", "status", "catalog_model", "catalog_source", "input", "output")
    records = [
        # Priced from the OpenRouter reference catalog at exactly the dated card: seeded.
        ("cliproxy", "cc/claude-opus-5-5", "resolved", "anthropic/claude-opus-5.5", "openrouter:reference", 4.0, 20.0),
        ("cliproxy", "cc/claude-opus-5", "resolved", "anthropic/claude-opus-5", "openrouter:reference", 5.0, 25.0),
        ("cliproxy", "cc/claude-sonnet-5", "resolved", "anthropic/claude-sonnet-5", "openrouter:reference", 2.0, 10.0),
        # Input rate differs from the card, so the card's cache-read rate may not apply.
        ("cliproxy", "cc/claude-opus-4-8", "resolved", "anthropic/claude-opus-4.8", "openrouter:reference", 6.0, 25.0),
        # Priced from the endpoint's own listing, not the reference catalog. It also
        # makes the bare model ambiguous for rollup buckets.
        (
            "openai_compat:ep1",
            "cc/claude-sonnet-5",
            "resolved",
            "anthropic/claude-sonnet-5",
            "openai_compat:ep1",
            2.0,
            10.0,
        ),
        ("cliproxy", "cc/claude-opus-5-1", "unresolved", None, None, None, None),
    ]
    await session.execute(
        text(
            "INSERT INTO external_model_prices (provider, incoming_model, raw_incoming_model, status,"
            " catalog_model, catalog_source, input_per_1m, output_per_1m)"
            " VALUES (:provider, :model, :model, :status, :catalog_model, :catalog_source, :input, :output)"
        ),
        [dict(zip(columns, record, strict=True)) for record in records],
    )


async def _seed_cache_read_rollup_state(
    session,
    *,
    accounts: dict[str, float],
    api_keys: dict[str, float],
    watermark: str = _CACHE_READ_WATERMARK,
) -> None:
    """Lifetime totals as folded so far, and every fold watermark at ``watermark``."""

    for account_id, total in accounts.items():
        await session.execute(
            text(
                "INSERT INTO account_usage_rollups (account_id, request_count, input_tokens,"
                " output_tokens, cached_input_tokens, total_cost_usd) VALUES (:id, 0, 0, 0, 0, :total)"
            ),
            {"id": account_id, "total": total},
        )
    for api_key_id, total in api_keys.items():
        await session.execute(
            text(
                "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at)"
                " VALUES (:id, :id, :hash, :prefix, 1, '2026-09-20 00:00:00')"
            ),
            {"id": api_key_id, "hash": f"hash_{api_key_id}", "prefix": f"sk-{api_key_id}"},
        )
        await session.execute(
            text(
                "INSERT INTO api_key_usage_rollups (api_key_id, request_count, input_tokens,"
                " output_tokens, cached_input_tokens, total_cost_usd) VALUES (:id, 0, 0, 0, 0, :total)"
            ),
            {"id": api_key_id, "total": total},
        )
    await session.execute(
        text(
            "UPDATE account_usage_rollup_state SET folded_through = :wm, hourly_folded_through = :wm,"
            " conversation_folded_through = :wm, upgrade_repair_from = NULL"
        ),
        {"wm": watermark},
    )


async def _cache_read_totals(session) -> dict[str, float]:
    rows = (
        await session.execute(
            text(
                "SELECT 'account:' || account_id, total_cost_usd FROM account_usage_rollups"
                " UNION ALL SELECT 'key:' || api_key_id, total_cost_usd FROM api_key_usage_rollups"
            )
        )
    ).all()
    return {row[0]: float(row[1]) for row in rows}


async def _cache_read_marker(session) -> str:
    marker = (await session.execute(text("SELECT upgrade_repair_from FROM account_usage_rollup_state"))).scalar_one()
    return str(marker)


async def _cache_read_rates(session_factory) -> dict[str, float | None]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                text("SELECT provider, incoming_model, cached_input_per_1m FROM external_model_prices")
            )
        ).all()
    return {f"{row[0]} {row[1]}": row[2] for row in rows}


async def _downgrade_and_rerun_cache_read_migration(db_url: str, session_factory, snapshot) -> None:
    """Downgrade keeps the rate column, its rates and every cost; a rerun changes nothing more."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    before = await snapshot()
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), _CACHE_READ_PARENT))
    async with session_factory() as session:
        price_columns = {
            row[1] for row in (await session.execute(text("PRAGMA table_info(external_model_prices)"))).all()
        }
    assert "cached_input_per_1m" in price_columns
    assert await snapshot() == before
    assert await _cache_read_rates(session_factory) == pytest.approx(_CACHE_READ_SEEDED_RATES)

    await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_REVISION, bootstrap_legacy=False))
    assert await snapshot() == before
    assert await _cache_read_rates(session_factory) == pytest.approx(_CACHE_READ_SEEDED_RATES)


@pytest.mark.asyncio
async def test_external_cache_read_pricing_migration_reprices_full_rate_rows(tmp_path):
    """Rows charged the input rate for cache reads drop to the published rate; folded totals follow."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'external-cache-read-rows.sqlite'}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_PARENT, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await _seed_cache_read_prices(session)
            await session.execute(
                text(_CACHE_READ_LOG_INSERT),
                [
                    _cache_read_log("req_a", "2026-09-20 12:00:00", 0.42, account_id="acc_cr", api_key_id="key_a"),
                    _cache_read_log(
                        "req_b",
                        "2026-09-20 12:05:00",
                        1.05,
                        model="cc/claude-opus-5",
                        shape=_OPUS_5_SHAPE,
                        account_id="acc_cr",
                        api_key_id="key_a",
                    ),
                    _cache_read_log("req_upper", "2026-09-20 12:10:00", 0.42, model="CC/Claude-Opus-5-5"),
                    # One request logged twice. The account rollup folded only the higher id.
                    _cache_read_log("req_dup", "2026-09-20 13:00:00", 0.42, account_id="acc_cr", api_key_id="key_a"),
                    _cache_read_log("req_dup", "2026-09-20 13:00:00", 0.42, account_id="acc_cr", api_key_id="key_a"),
                    _cache_read_log(
                        "req_deleted",
                        "2026-09-20 13:05:00",
                        0.42,
                        account_id="acc_cr",
                        api_key_id="key_a",
                        deleted_at="2026-09-20 14:00:00",
                    ),
                    _cache_read_log(
                        "req_warmup",
                        "2026-09-20 13:10:00",
                        0.42,
                        account_id="acc_cr",
                        api_key_id="key_a",
                        request_kind="warmup",
                    ),
                    # Bucket-ambiguous model, but this row's own record is seeded.
                    _cache_read_log("req_sonnet", "2026-09-20 13:15:00", 0.21, model="cc/claude-sonnet-5"),
                    # After the fold watermark, so no rollup holds it yet.
                    _cache_read_log("req_live", "2026-09-21 06:00:00", 0.42),
                    _cache_read_log("req_published", "2026-09-20 14:00:00", 0.078),
                    _cache_read_log("req_other_cost", "2026-09-20 14:05:00", 0.5),
                    _cache_read_log("req_no_output", "2026-09-20 14:10:00", 0.4, shape=(100_000, 90_000, None)),
                    _cache_read_log("req_billed", "2026-09-20 14:15:00", 0.42, cost_source="upstream_billed"),
                    _cache_read_log("req_static", "2026-09-20 14:20:00", 0.42, cost_source="static_table"),
                    _cache_read_log("req_changed_rate", "2026-09-20 14:25:00", 0.625, model="cc/claude-opus-4-8"),
                    _cache_read_log("req_other_provider", "2026-09-20 14:30:00", 0.42, source="openrouter_sidecar"),
                    _cache_read_log(
                        "req_endpoint",
                        "2026-09-20 14:35:00",
                        0.21,
                        model="cc/claude-sonnet-5",
                        source="openai_compat:ep1",
                    ),
                    _cache_read_log("req_uncached", "2026-09-20 14:40:00", 0.42, shape=(100_000, 0, 1_000)),
                ],
            )
            await _seed_cache_read_rollup_state(
                session, accounts={"acc_cr": 40.0}, api_keys={"key_a": 100.0, "key_b": 50.0}
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_REVISION, bootstrap_legacy=False))

        async def _snapshot():
            async with session_factory() as session:
                rows = (await session.execute(text("SELECT request_id, cost_usd FROM request_logs ORDER BY id"))).all()
                return (
                    {row[0]: row[1] for row in rows},
                    [row[1] for row in rows if row[0] == "req_dup"],
                    await _cache_read_totals(session),
                    await _cache_read_marker(session),
                )

        costs, dup_costs, totals, marker = await _snapshot()
        assert await _cache_read_rates(session_factory) == pytest.approx(_CACHE_READ_SEEDED_RATES)
        assert costs == pytest.approx(
            {
                "req_a": 0.078,
                "req_b": 0.24,
                "req_upper": 0.078,
                "req_dup": 0.078,
                "req_deleted": 0.078,
                "req_warmup": 0.078,
                "req_sonnet": 0.048,
                "req_live": 0.078,
                "req_published": 0.078,
                "req_other_cost": 0.5,
                "req_no_output": 0.4,
                "req_billed": 0.42,
                "req_static": 0.42,
                "req_changed_rate": 0.625,
                "req_other_provider": 0.42,
                "req_endpoint": 0.21,
                "req_uncached": 0.42,
            }
        )
        assert dup_costs == pytest.approx([0.078, 0.078])
        # Opus 5.5 rows move by -0.342, the Opus 5 row by -0.81 and the Sonnet 5 row by
        # -0.162. The API-key rollup counts every folded non-warmup row, soft-deleted
        # included. The account rollup counts a duplicate group once and skips
        # soft-deleted rows.
        assert totals == pytest.approx(
            {
                "account:acc_cr": 40.0 - 0.342 * 2 - 0.81,
                "key:key_a": 100.0 - 0.342 * 4 - 0.81,
                "key:key_b": 50.0 - 0.342 - 0.162,
            }
        )
        assert marker.startswith("2026-09-20 12:00:00")

        await _downgrade_and_rerun_cache_read_migration(db_url, session_factory, _snapshot)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_external_cache_read_pricing_migration_moves_buckets_below_refold_floor_by_surviving_rows(tmp_path):
    """Buckets the repair cannot refold move by their surviving rows' deltas; pruned rows keep their cost."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'external-cache-read-buckets.sqlite'}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_PARENT, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await _seed_cache_read_prices(session)
            opus_5 = "cc/claude-opus-5"
            # Retention pruned everything before 10:30, so the repair refolds from 11:00.
            await session.execute(
                text(_CACHE_READ_LOG_INSERT),
                [
                    _cache_read_log(
                        "req_kept_1", "2026-09-20 10:30:00", 1.05, model=opus_5, shape=_OPUS_5_SHAPE, api_key_id="key_p"
                    ),
                    _cache_read_log(
                        "req_kept_2", "2026-09-20 10:45:00", 1.05, model=opus_5, shape=_OPUS_5_SHAPE, api_key_id="key_p"
                    ),
                    # Neither figure, so it keeps its cost.
                    _cache_read_log("req_kept_other_cost", "2026-09-20 10:40:00", 0.5, api_key_id="key_p"),
                    _cache_read_log("req_above_floor", "2026-09-20 12:10:00", 0.42, api_key_id="key_p"),
                ],
            )
            await session.execute(
                text(_CACHE_READ_HOURLY_INSERT),
                [
                    # Three pruned requests. The total equals the full-input-rate
                    # figure, but a bucket records neither the integration nor the
                    # cost source of its rows, so it may hold upstream-billed costs.
                    _cache_read_bucket("08:00", 3, 1.26),
                    # Two pruned requests and the two surviving Opus 5 rows.
                    _cache_read_bucket("10:00", 4, 4.2, model=opus_5, shape=_OPUS_5_SHAPE),
                    # A pruned full-rate request and the surviving row at another cost.
                    _cache_read_bucket("10:00", 2, 0.92),
                    # Above the floor: the repair refolds it from raw.
                    _cache_read_bucket("12:00", 1, 0.42),
                ],
            )
            await session.execute(
                text(_CACHE_READ_QUARTER_INSERT),
                [
                    _cache_read_bucket("08:00", 2, 0.84),
                    _cache_read_bucket("08:15", 1, 0.42),
                    *(
                        _cache_read_bucket(slot, 1, 1.05, model=opus_5, shape=_OPUS_5_SHAPE)
                        for slot in ("10:00", "10:15", "10:30", "10:45")
                    ),
                    _cache_read_bucket("10:00", 1, 0.42),
                    _cache_read_bucket("10:30", 1, 0.5),
                    _cache_read_bucket("12:00", 1, 0.42),
                ],
            )
            await _seed_cache_read_rollup_state(session, accounts={}, api_keys={"key_p": 200.0})
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_REVISION, bootstrap_legacy=False))

        async def _snapshot():
            async with session_factory() as session:
                hourly = (
                    await session.execute(
                        text("SELECT bucket_epoch, model, cost_usd FROM request_usage_hourly_rollups")
                    )
                ).all()
                quarter = (
                    await session.execute(
                        text("SELECT slot_epoch, model, cost_usd FROM request_demand_quarter_rollups")
                    )
                ).all()
                logs = (await session.execute(text("SELECT request_id, cost_usd FROM request_logs"))).all()
                return (
                    {(_cache_read_clock(row[0]), row[1]): row[2] for row in hourly},
                    {(_cache_read_clock(row[0]), row[1]): row[2] for row in quarter},
                    {row[0]: row[1] for row in logs},
                    await _cache_read_totals(session),
                    await _cache_read_marker(session),
                )

        hourly, quarter, costs, totals, marker = await _snapshot()
        assert costs == pytest.approx(
            {"req_kept_1": 0.24, "req_kept_2": 0.24, "req_kept_other_cost": 0.5, "req_above_floor": 0.078}
        )
        # Below the 11:00 floor a bucket moves by its surviving rows' deltas
        # (2 x -0.81 in the Opus 5 hour), and its pruned rows keep their cost.
        assert hourly == pytest.approx(
            {
                ("08:00", "cc/claude-opus-5-5"): 1.26,
                ("10:00", "cc/claude-opus-5"): 4.2 - 0.81 * 2,
                ("10:00", "cc/claude-opus-5-5"): 0.92,
                ("12:00", "cc/claude-opus-5-5"): 0.42,
            }
        )
        assert quarter == pytest.approx(
            {
                ("08:00", "cc/claude-opus-5-5"): 0.84,
                ("08:15", "cc/claude-opus-5-5"): 0.42,
                ("10:00", "cc/claude-opus-5"): 1.05,
                ("10:15", "cc/claude-opus-5"): 1.05,
                ("10:30", "cc/claude-opus-5"): 0.24,
                ("10:45", "cc/claude-opus-5"): 0.24,
                ("10:00", "cc/claude-opus-5-5"): 0.42,
                ("10:30", "cc/claude-opus-5-5"): 0.5,
                ("12:00", "cc/claude-opus-5-5"): 0.42,
            }
        )
        # Only repriced surviving rows move the key total: 2 x -0.81 and -0.342.
        assert totals == pytest.approx({"key:key_p": 200.0 - 0.81 * 2 - 0.342})
        assert marker.startswith("2026-09-20 10:00:00")

        await _downgrade_and_rerun_cache_read_migration(db_url, session_factory, _snapshot)
    finally:
        await engine.dispose()


_GPT61_REVISION = "20261003_010000_backfill_gpt_6_1_sol_costs"
_GPT61_WATERMARK = "2026-10-02 12:00:00"
_GPT61_LOG_INSERT = (
    "INSERT INTO request_logs (account_id, api_key_id, request_id, requested_at, model, service_tier,"
    " input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, latency_ms, status, cost_usd,"
    " cost_source, price_status, request_kind, deleted_at)"
    " VALUES ('acc_61', 'key_61', :request_id, :requested_at, :model, :service_tier, :input_tokens,"
    " :output_tokens, :cached_input_tokens, NULL, 100, :status, :cost_usd, :cost_source, :price_status,"
    " :request_kind, :deleted_at)"
)
# Every seeded bucket holds two requests of ``acc_61`` / ``key_61`` with tier
# ``default``, kind ``normal`` and no reasoning effort.
_GPT61_HOURLY_INSERT = (
    "INSERT INTO request_usage_hourly_rollups (bucket_epoch, account_id, api_key_id, model, service_tier,"
    " request_kind, is_deleted, request_count, error_count, input_tokens, output_tokens,"
    " output_or_reasoning_tokens, cached_input_tokens, cached_input_tokens_clamped, cost_usd, cost_count)"
    " VALUES (:epoch, 'acc_61', 'key_61', :model, 'default', 'normal', 0, 2, 0, 0, 0, 0, 0, 0, :cost_usd,"
    " :cost_count)"
)
_GPT61_QUARTER_INSERT = (
    "INSERT INTO request_demand_quarter_rollups (slot_epoch, account_id, api_key_id, model, reasoning_effort,"
    " request_kind, status, is_deleted, request_count, input_tokens, output_or_reasoning_tokens,"
    " cached_input_tokens, cost_usd)"
    " VALUES (:epoch, 'acc_61', 'key_61', :model, :sentinel, 'normal', 'success', 0, 2, 0, 0, 0, :cost_usd)"
)


def _gpt61_epoch(clock: str) -> int:
    """Epoch seconds of ``HH:MM`` on 2026-10-01, naive UTC like the rollup tables."""

    return int((datetime.fromisoformat(f"2026-10-01 {clock}:00") - datetime(1970, 1, 1)).total_seconds())


def _gpt61_log(
    request_id: str,
    requested_at: str,
    *,
    model: str = "gpt-6.1-sol",
    tokens: tuple[int, int, int] | None = (200_000, 0, 1_000_000),
    service_tier: str = "default",
    status: str = "success",
    cost_usd: float | None = None,
    cost_source: str | None = None,
    price_status: str | None = None,
    request_kind: str = "normal",
    deleted_at: str | None = None,
) -> dict[str, object]:
    """Bind values for ``_GPT61_LOG_INSERT``. ``tokens`` is (input, cached input, output)."""

    input_tokens, cached_input_tokens, output_tokens = tokens if tokens is not None else (None, None, None)
    return {
        "request_id": request_id,
        "requested_at": requested_at,
        "model": model,
        "service_tier": service_tier,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "status": status,
        "cost_usd": cost_usd,
        "cost_source": cost_source,
        "price_status": price_status,
        "request_kind": request_kind,
        "deleted_at": deleted_at,
    }


def test_gpt_6_1_sol_backfill_prefilter_lowers_model_for_postgres() -> None:
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    migration = importlib.import_module(f"app.db.alembic.versions.{_GPT61_REVISION}")
    request_logs = sa.table("request_logs", sa.column("model", sa.String()))
    compiled = str(
        migration._model_match(request_logs).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "lower(request_logs.model) LIKE '%%gpt-6.1-sol%%'" in compiled


@pytest.mark.asyncio
async def test_gpt_6_1_sol_cost_backfill_prices_null_rows_and_the_rollups_that_folded_them(tmp_path):
    """NULL GPT-6.1 Sol rows gain the list price, and each rollup that folded them gains the same amount."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'gpt-6-1-sol-backfill.sqlite'}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, _CACHE_READ_REVISION, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await _seed_cache_read_rollup_state(
                session, accounts={"acc_61": 50.0}, api_keys={"key_61": 80.0}, watermark=_GPT61_WATERMARK
            )
            await session.execute(
                text(_GPT61_LOG_INSERT),
                [
                    # The earliest surviving row, so the repair cannot refold its hour.
                    _gpt61_log("req_below_floor", "2026-10-01 00:05:00"),
                    _gpt61_log("req_std", "2026-10-01 05:00:00", tokens=(200_000, 100_000, 1_000_000)),
                    _gpt61_log("req_snapshot", "2026-10-01 05:01:00", model="GPT-6.1-SOL-20261001"),
                    _gpt61_log("req_openai", "2026-10-01 05:02:00", model="openai/gpt-6.1-sol"),
                    _gpt61_log("req_cc", "2026-10-01 05:03:00", model="cc/gpt-6.1-sol"),
                    _gpt61_log("req_flex", "2026-10-01 05:04:00", service_tier="flex"),
                    _gpt61_log("req_priority", "2026-10-01 05:05:00", service_tier="priority"),
                    _gpt61_log("req_long", "2026-10-01 05:06:00", tokens=(300_000, 0, 1_000_000)),
                    # One duplicate group: the account rollup folds only its highest id.
                    _gpt61_log("req_dup", "2026-10-01 05:07:00"),
                    _gpt61_log("req_dup", "2026-10-01 05:07:00"),
                    _gpt61_log("req_warmup", "2026-10-01 05:08:00", request_kind="warmup"),
                    _gpt61_log("req_deleted", "2026-10-01 05:09:00", deleted_at="2026-10-02 00:00:00"),
                    # After the lifetime watermark, so the next fold adds it.
                    _gpt61_log("req_late", "2026-10-02 18:00:00"),
                    # Another model, a price already settled, or nothing to price.
                    _gpt61_log("req_pro", "2026-10-01 06:00:00", model="gpt-6.1-sol-pro"),
                    _gpt61_log("req_unrelated", "2026-10-01 06:01:00", model="unrelated/gpt-6.1-sol"),
                    _gpt61_log("req_priced", "2026-10-01 06:02:00", cost_usd=1.0, cost_source="static_table"),
                    _gpt61_log("req_billed", "2026-10-01 06:03:00", cost_source="upstream_billed"),
                    _gpt61_log("req_pending", "2026-10-01 06:04:00", price_status="pending"),
                    _gpt61_log("req_error", "2026-10-01 06:05:00", tokens=None, status="error", service_tier="auto"),
                ],
            )
            await session.execute(
                text(_GPT61_HOURLY_INSERT),
                [
                    # Also holds a request retention has since pruned.
                    {"epoch": _gpt61_epoch("00:00"), "model": "gpt-6.1-sol", "cost_usd": 0.0, "cost_count": 0},
                    {"epoch": _gpt61_epoch("00:00"), "model": "gpt-6-sol", "cost_usd": 3.0, "cost_count": 2},
                    {"epoch": _gpt61_epoch("05:00"), "model": "gpt-6.1-sol", "cost_usd": 0.0, "cost_count": 0},
                ],
            )
            await session.execute(
                text(_GPT61_QUARTER_INSERT),
                [
                    {
                        "epoch": _gpt61_epoch(clock),
                        "model": "gpt-6.1-sol",
                        "sentinel": _ROLLUP_SENTINEL,
                        "cost_usd": 0.0,
                    }
                    for clock in ("00:00", "05:00")
                ],
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, _GPT61_REVISION, bootstrap_legacy=False))

        async def _snapshot():
            async with session_factory() as session:
                logs = (
                    await session.execute(
                        text("SELECT request_id, cost_usd, cost_source, price_status FROM request_logs ORDER BY id")
                    )
                ).all()
                hourly = (
                    await session.execute(
                        text("SELECT bucket_epoch, model, cost_usd, cost_count FROM request_usage_hourly_rollups")
                    )
                ).all()
                quarter = (
                    await session.execute(
                        text("SELECT slot_epoch, model, cost_usd FROM request_demand_quarter_rollups")
                    )
                ).all()
                watermarks = (
                    await session.execute(
                        text("SELECT folded_through, hourly_folded_through FROM account_usage_rollup_state")
                    )
                ).one()
                return (
                    [tuple(row) for row in logs],
                    {(_cache_read_clock(row[0]), row[1]): (row[2], row[3]) for row in hourly},
                    {(_cache_read_clock(row[0]), row[1]): row[2] for row in quarter},
                    await _cache_read_totals(session),
                    (str(watermarks[0]), str(watermarks[1]), await _cache_read_marker(session)),
                )

        logs, hourly, quarter, totals, state = await _snapshot()
        costs = {row[0]: row[1] for row in logs}
        assert {request_id: cost for request_id, cost in costs.items() if cost is not None} == pytest.approx(
            {
                "req_below_floor": 10.4,
                "req_std": 10.21,
                "req_snapshot": 10.4,
                "req_openai": 10.4,
                "req_cc": 10.4,
                "req_flex": 5.2,
                "req_priority": 20.8,
                "req_long": 16.2,
                "req_dup": 10.4,
                "req_warmup": 10.4,
                "req_deleted": 10.4,
                "req_late": 10.4,
                "req_priced": 1.0,
            }
        )
        assert [row[1] for row in logs if row[0] == "req_dup"] == pytest.approx([10.4, 10.4])
        assert {request_id for request_id, cost in costs.items() if cost is None} == {
            "req_pro",
            "req_unrelated",
            "req_billed",
            "req_pending",
            "req_error",
        }
        provenance = {row[0]: (row[2], row[3]) for row in logs}
        assert {
            provenance[request_id]
            for request_id in costs
            if request_id not in {"req_priced"} and costs[request_id] is not None
        } == {("static_table", None)}
        assert provenance["req_billed"] == ("upstream_billed", None)
        assert provenance["req_pending"] == (None, "pending")
        assert provenance["req_pro"] == (None, None)

        # 00:00 is below the refold floor: its bucket and slot gain the surviving
        # row, and the pruned request stays unpriced. Another model's bucket in
        # that hour is untouched. 05:00 is left for the repair to refold.
        assert {key: cost for key, (cost, _) in hourly.items()} == pytest.approx(
            {("00:00", "gpt-6.1-sol"): 10.4, ("00:00", "gpt-6-sol"): 3.0, ("05:00", "gpt-6.1-sol"): 0.0}
        )
        assert {key: count for key, (_, count) in hourly.items()} == {
            ("00:00", "gpt-6.1-sol"): 1,
            ("00:00", "gpt-6-sol"): 2,
            ("05:00", "gpt-6.1-sol"): 0,
        }
        assert quarter == pytest.approx({("00:00", "gpt-6.1-sol"): 10.4, ("05:00", "gpt-6.1-sol"): 0.0})

        # Rows the lifetime rollups folded: 10.4 x 5 (below floor, snapshot,
        # openai, cc, the duplicate group's highest id), 10.21, 5.2, 20.8 and
        # 16.2. The API-key rollup also counts the duplicate's lower id and the
        # soft-deleted row. Warmup traffic and the late row count in neither.
        assert totals == pytest.approx({"account:acc_61": 50.0 + 104.41, "key:key_61": 80.0 + 104.41 + 10.4 * 2})
        assert state[0].startswith(_GPT61_WATERMARK)
        assert state[1].startswith(_GPT61_WATERMARK)
        # The earliest priced hour. The repair itself starts at 01:00, the first
        # hour the surviving rows fully cover.
        assert state[2].startswith("2026-10-01 00:00:00")

        before = await _snapshot()
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), _CACHE_READ_REVISION))
        assert await _snapshot() == before
        await to_thread.run_sync(lambda: run_upgrade(db_url, _GPT61_REVISION, bootstrap_legacy=False))
        assert await _snapshot() == before
    finally:
        await engine.dispose()


async def _seed_astra_backfill_fixture(session_factory, *, watermark: str) -> None:
    """Duplicate group, external-provenance rows, and rows that must not move.

    ``req_dup`` is the duplicate shape from #904: two rows sharing
    ``(account_id, request_id, requested_at)``, the HIGHER id already priced
    and folded, the lower one NULL. ``deduped_usage_aggregate_stmt`` folds only
    the max-id row, so the account rollup must not gain a second charge.
    """

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at)"
                " VALUES ('key_astra', 'astra', 'hash_astra', 'sk-astra', 1, '2026-09-01 00:00:00')"
            )
        )
        await session.execute(
            text(
                """
                INSERT INTO request_logs (
                    account_id, api_key_id, request_id, requested_at, model, source,
                    input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                    latency_ms, status, cost_usd, cost_source, price_status, request_kind
                )
                VALUES
                  ('acc_astra', 'key_astra', 'req_plain', '2026-09-08 00:00:00', 'gpt-6-astra',
                   NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_dup', '2026-09-08 00:02:00', 'gpt-6-astra',
                   NULL, 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_dup', '2026-09-08 00:02:00', 'gpt-6-astra',
                   NULL, 200000, 1000000, 0, 0, 100, 'success', 52.0, 'static_table', NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_billed', '2026-09-08 00:03:00', 'openai/gpt-6-astra',
                   'openrouter', 200000, 1000000, 0, 0, 100, 'success', NULL, 'upstream_billed', NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_pending', '2026-09-08 00:04:00', 'openai/gpt-6-astra',
                   'openrouter', 200000, 1000000, 0, 0, 100, 'success', NULL, NULL, 'pending', 'normal'),
                  ('acc_astra', 'key_astra', 'req_preexisting', '2026-09-08 00:05:00', 'gpt-6-astra',
                   NULL, 1000000, 1000000, 0, 0, 100, 'success', 60.0, NULL, NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_other_model', '2026-09-08 00:06:00', 'gpt-5.6-sol',
                   NULL, 1000000, 1000000, 0, 0, 100, 'success', 35.0, NULL, NULL, 'normal'),
                  ('acc_astra', 'key_astra', 'req_unknown', '2026-09-08 00:07:00', 'gpt-6-not-a-real-model',
                   NULL, 1000, 1000, 0, 0, 100, 'success', NULL, NULL, NULL, 'normal')
                """
            )
        )
        # Pre-migration folded truth. The account reader collapses the
        # duplicate group to its max-id row: 52 + 60 + 35 = 147. The API-key
        # reader does not deduplicate, but only these same three rows carry a
        # cost, so it also starts at 147.
        await session.execute(
            text(
                "INSERT INTO account_usage_rollups (account_id, request_count, input_tokens,"
                " output_tokens, cached_input_tokens, total_cost_usd)"
                " VALUES ('acc_astra', 3, 0, 0, 0, 147.0)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO api_key_usage_rollups (api_key_id, request_count, input_tokens,"
                " output_tokens, cached_input_tokens, total_cost_usd)"
                " VALUES ('key_astra', 3, 0, 0, 0, 147.0)"
            )
        )
        await session.commit()
        await session.execute(
            text(
                "UPDATE account_usage_rollup_state SET folded_through = :wm,"
                " hourly_folded_through = :wm, conversation_folded_through = :wm,"
                " upgrade_repair_from = NULL"
            ),
            {"wm": watermark},
        )
        await session.commit()


async def _deduped_account_total(session, *, watermark: str) -> float:
    """Account total recomputed the way ``deduped_usage_aggregate_stmt`` reads it."""

    return float(
        (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM request_logs WHERE id IN ("
                    "  SELECT MAX(id) FROM request_logs"
                    "  WHERE request_kind NOT IN ('warmup','limit_warmup')"
                    "    AND deleted_at IS NULL AND account_id IS NOT NULL"
                    "    AND requested_at <= :wm"
                    "  GROUP BY account_id, request_id, requested_at)"
                ),
                {"wm": watermark},
            )
        ).scalar_one()
    )


@pytest.mark.asyncio
async def test_gpt_6_astra_backfill_preserves_external_price_provenance(tmp_path):
    """Rows whose writer owns the price keep their NULL cost and provenance.

    A NULL ``cost_usd`` on an externally priced row is the resolver's answer,
    not a gap. Overwriting it with a substring-matched static list price also
    destroys the ``cost_source``/``price_status`` that says who owns the row.
    """

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'astra-provenance.sqlite'}"
    watermark = "2026-09-08 12:00:00"
    await to_thread.run_sync(
        lambda: run_upgrade(db_url, "20260903_000000_merge_fork_and_upstream_1_24_heads", bootstrap_legacy=True)
    )
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _seed_astra_backfill_fixture(session_factory, watermark=watermark)
        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        async with session_factory() as session:
            rows = (
                await session.execute(text("SELECT request_id, cost_usd, cost_source, price_status FROM request_logs"))
            ).all()
    finally:
        await engine.dispose()

    by_id = {row[0]: row for row in rows}

    # Externally owned rows: untouched, including their provenance.
    assert by_id["req_billed"][1] is None
    assert by_id["req_billed"][2] == "upstream_billed"
    assert by_id["req_pending"][1] is None
    assert by_id["req_pending"][3] == "pending"

    # Pre-existing prices are never recomputed or re-stamped.
    assert by_id["req_preexisting"][1] == pytest.approx(60.0)
    assert by_id["req_preexisting"][2] is None
    assert by_id["req_other_model"][1] == pytest.approx(35.0)
    assert by_id["req_unknown"][1] is None

    # Rows with no declared owner are still repriced.
    assert by_id["req_plain"][1] == pytest.approx(52.0)
    assert by_id["req_plain"][2] == "static_table"


@pytest.mark.asyncio
async def test_gpt_6_astra_backfill_does_not_double_count_duplicate_request_rows(tmp_path):
    """The account rollup must equal what the deduplicating reader computes."""

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'astra-dupes.sqlite'}"
    watermark = "2026-09-08 12:00:00"
    await to_thread.run_sync(
        lambda: run_upgrade(db_url, "20260903_000000_merge_fork_and_upstream_1_24_heads", bootstrap_legacy=True)
    )
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _seed_astra_backfill_fixture(session_factory, watermark=watermark)
        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        async with session_factory() as session:
            account_total = (
                await session.execute(
                    text("SELECT total_cost_usd FROM account_usage_rollups WHERE account_id = 'acc_astra'")
                )
            ).scalar_one()
            key_total = (
                await session.execute(
                    text("SELECT total_cost_usd FROM api_key_usage_rollups WHERE api_key_id = 'key_astra'")
                )
            ).scalar_one()
            reader_total = await _deduped_account_total(session, watermark=watermark)
    finally:
        await engine.dispose()

    # The lower-id NULL row of `req_dup` is repriced but is NOT its group's
    # max id, so the account rollup gains only `req_plain` ($52): 147 -> 199.
    # Folding the repriced duplicate too would give 251.
    assert account_total == pytest.approx(199.0)
    assert account_total == pytest.approx(reader_total)

    # The API-key aggregate does not deduplicate, so BOTH repriced rows count
    # there: 147 + 52 + 52 = 251.
    assert key_total == pytest.approx(251.0)


def test_gpt_6_astra_backfill_batches_updates_and_discards_folded_rows(monkeypatch):
    """Each fetch is persisted and folded before the next fetch begins."""
    migration = importlib.import_module("app.db.alembic.versions.20260909_000000_backfill_gpt_6_astra_costs")

    def _row(index: int) -> dict[str, object]:
        return {
            "id": index,
            "account_id": "account",
            "api_key_id": "key",
            "request_id": f"request-{index}",
            "request_kind": "normal",
            "deleted_at": None,
            "requested_at": "2026-09-08 00:00:00",
            "model": "gpt-6-astra",
            "service_tier": None,
            "input_tokens": 1,
            "output_tokens": 1,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
        }

    rows_by_batch = [
        [_row(index) for index in range(1, 4)],
        [_row(index) for index in range(4, 6)],
        [],
    ]
    pending_batches = iter(rows_by_batch)
    persisted: list[list[int]] = []
    accumulated: list[list[int]] = []
    applied: list[tuple[dict[str, float], dict[str, float]]] = []

    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return next(pending_batches)

    class _Result:
        def mappings(self):
            return _Rows()

    class _Bind:
        def execute(self, _statement, _parameters=None):
            return _Result()

    bind = _Bind()
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(migration, "_has_table", lambda *_args: True)
    monkeypatch.setattr(migration, "_columns", lambda *_args: set())
    monkeypatch.setattr(migration, "_read_watermark", lambda *_args: migration.datetime(2026, 9, 9))
    monkeypatch.setattr(migration, "_owns_price_elsewhere", lambda *_args: True)
    monkeypatch.setattr(migration, "_calculate_cost", lambda **_kwargs: 1.0)
    monkeypatch.setattr(
        migration,
        "_update_costs_bulk",
        lambda _bind, _table, updates, **_kwargs: persisted.append(
            [int(update["_request_log_id"]) for update in updates]
        ),
    )

    def _accumulate(_bind, rows):
        accumulated.append([int(row["id"]) for row in rows])
        return ({"account": float(len(rows))}, {"key": float(len(rows))})

    monkeypatch.setattr(migration, "_accumulate_deltas", _accumulate)
    monkeypatch.setattr(
        migration,
        "_apply_deltas",
        lambda _bind, account, keys, **_kwargs: applied.append((account, keys)),
    )
    monkeypatch.setattr(migration, "_arm_time_rollup_repair", lambda *_args: None)

    migration.upgrade()

    assert persisted == [[1, 2, 3], [4, 5]]
    assert accumulated == [[1, 2, 3], [4, 5]]
    assert applied == [
        ({"account": 3.0}, {"key": 3.0}),
        ({"account": 2.0}, {"key": 2.0}),
    ]


@pytest.mark.asyncio
async def test_gpt_6_astra_backfill_handles_more_rows_than_the_sqlite_variable_limit(tmp_path):
    """The duplicate-group lookup must not overflow SQLite's bind-parameter cap.

    Each id in that lookup's ``IN`` list is one bind parameter. SQLite's
    default ``SQLITE_LIMIT_VARIABLE_NUMBER`` is 999 on builds older than 3.32,
    so a batch-sized (1000) list raises "too many SQL variables" there - and it
    would raise AFTER the per-row cost UPDATEs had already run, leaving
    repriced rows without their rollup deltas. The limit is lowered here so the
    guard is exercised on modern libsqlite too, which otherwise allows 32766.
    """

    row_count = 1200
    watermark = "2026-09-08 12:00:00"
    db_path = tmp_path / "astra-varlimit.sqlite"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    await to_thread.run_sync(
        lambda: run_upgrade(db_url, "20260903_000000_merge_fork_and_upstream_1_24_heads", bootstrap_legacy=True)
    )
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at)"
                    " VALUES ('key_v', 'v', 'hash_v', 'sk-v', 1, '2026-09-01 00:00:00')"
                )
            )
            for index in range(row_count):
                await session.execute(
                    text(
                        "INSERT INTO request_logs (account_id, api_key_id, request_id, requested_at,"
                        " model, input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,"
                        " latency_ms, status, cost_usd, request_kind)"
                        " VALUES ('acc_v', 'key_v', :rid, '2026-09-08 00:00:00', 'gpt-6-astra',"
                        " 200000, 1000000, 0, 0, 100, 'success', NULL, 'normal')"
                    ),
                    {"rid": f"req_v_{index}"},
                )
            await session.execute(
                text(
                    "INSERT INTO account_usage_rollups (account_id, request_count, input_tokens,"
                    " output_tokens, cached_input_tokens, total_cost_usd) VALUES ('acc_v', 0, 0, 0, 0, 0.0)"
                )
            )
            await session.commit()
            await session.execute(text("UPDATE account_usage_rollup_state SET folded_through = :wm"), {"wm": watermark})
            await session.commit()
    finally:
        await engine.dispose()

    def _upgrade_with_lowered_variable_limit() -> None:
        import sqlite3

        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        def _lower_limit(dbapi_connection, _record):  # pragma: no cover - driver hook
            setlimit = getattr(dbapi_connection, "setlimit", None)
            if setlimit is not None:
                setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        # Class-level listener so it also covers the engine Alembic's env.py
        # builds internally, which is the one that runs the migration.
        event.listen(Engine, "connect", _lower_limit)
        try:
            run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        finally:
            event.remove(Engine, "connect", _lower_limit)

    await to_thread.run_sync(_upgrade_with_lowered_variable_limit)

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            priced = (
                await session.execute(text("SELECT COUNT(*) FROM request_logs WHERE cost_usd IS NOT NULL"))
            ).scalar_one()
            account_total = (
                await session.execute(
                    text("SELECT total_cost_usd FROM account_usage_rollups WHERE account_id = 'acc_v'")
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    # Every row repriced, and every one carried its delta into the rollup:
    # a mid-migration overflow would leave costs written but deltas missing.
    assert priced == row_count
    assert account_total == pytest.approx(52.0 * row_count)


@pytest.mark.asyncio
async def test_gpt_6_astra_backfill_arms_hourly_rollup_repair(tmp_path):
    """Hourly/demand buckets fold sum(cost_usd), so repriced hours need a refold."""

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'astra-hourly.sqlite'}"
    watermark = "2026-09-08 12:00:00"
    await to_thread.run_sync(
        lambda: run_upgrade(db_url, "20260903_000000_merge_fork_and_upstream_1_24_heads", bootstrap_legacy=True)
    )
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _seed_astra_backfill_fixture(session_factory, watermark=watermark)
        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        async with session_factory() as session:
            state = (
                await session.execute(
                    text(
                        "SELECT upgrade_repair_from, hourly_folded_through,"
                        " conversation_folded_through, folded_through"
                        " FROM account_usage_rollup_state"
                    )
                )
            ).one()
    finally:
        await engine.dispose()

    # Earliest repriced row is 2026-09-08 00:00:00, floored to its hour.
    assert str(state[0]).startswith("2026-09-08 00:00:00")
    # The migration arms the repair marker; it never moves a fold watermark.
    assert str(state[1]).startswith(watermark)
    assert str(state[2]).startswith(watermark)
    assert str(state[3]).startswith(watermark)


@pytest.mark.asyncio
async def test_gpt_6_astra_backfill_is_idempotent_and_rollback_is_non_destructive(tmp_path):
    """Re-running must not re-add deltas, and downgrade must not blank costs.

    Nothing distinguishes a row this migration priced from one the request
    path priced from the same static table, so a reversal keyed on the model
    or on ``cost_source`` would destroy costs the migration never wrote.
    """

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'astra-roundtrip.sqlite'}"
    watermark = "2026-09-08 12:00:00"
    parent_revision = "20260903_000000_merge_fork_and_upstream_1_24_heads"
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _totals():
        async with session_factory() as session:
            account_total = (
                await session.execute(
                    text("SELECT total_cost_usd FROM account_usage_rollups WHERE account_id = 'acc_astra'")
                )
            ).scalar_one()
            key_total = (
                await session.execute(
                    text("SELECT total_cost_usd FROM api_key_usage_rollups WHERE api_key_id = 'key_astra'")
                )
            ).scalar_one()
            costs = dict((await session.execute(text("SELECT request_id, cost_usd FROM request_logs"))).all())
            return account_total, key_total, costs

    try:
        await _seed_astra_backfill_fixture(session_factory, watermark=watermark)
        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        after_first = await _totals()

        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        after_second = await _totals()

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        after_downgrade = await _totals()

        # Round-trip: upgrading again after a downgrade still succeeds.
        await to_thread.run_sync(
            lambda: run_upgrade(db_url, "20260909_000000_backfill_gpt_6_astra_costs", bootstrap_legacy=False)
        )
        after_reupgrade = await _totals()
    finally:
        await engine.dispose()

    # Re-running adds no second delta and reprices nothing (rows are no
    # longer NULL), so every total is unchanged.
    assert after_second == after_first

    # Rollback preserves both the recomputed costs and the pre-existing ones.
    assert after_downgrade == after_first
    assert after_downgrade[2]["req_preexisting"] == pytest.approx(60.0)
    assert after_downgrade[2]["req_other_model"] == pytest.approx(35.0)
    assert after_downgrade[2]["req_billed"] is None

    assert after_reupgrade == after_first


@pytest.mark.asyncio
async def test_sidecar_free_model_cost_backfill_sets_zero_for_explicit_free_models(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sidecar-free-cost-backfill.sqlite'}"

    await to_thread.run_sync(
        lambda: run_upgrade(
            db_url,
            "20260614_000000_backfill_openrouter_omniroute_request_log_costs",
            bootstrap_legacy=True,
        )
    )

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, request_kind
                    )
                    VALUES
                      (NULL, 'req_openrouter_free', '2026-06-14 00:00:00',
                       'nvidia/nemotron-3-ultra-550b-a55b:free', 'openrouter_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_omniroute_free', '2026-06-14 00:01:00',
                       'oc/deepseek-v4-flash-free', 'omniroute_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_omniroute_free_stack', '2026-06-14 00:02:00',
                       'free-stack', 'omniroute_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_omniroute_opaque_free', '2026-06-14 00:03:00',
                       'oc/big-pickle', 'omniroute_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_openai_free_name', '2026-06-14 00:04:00',
                       'free-stack', NULL,
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_omniroute_unknown', '2026-06-14 00:05:00',
                       'oc/unknown-paid-model', 'omniroute_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal')
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        async with session_factory() as session:
            rows = (
                await session.execute(text("SELECT request_id, cost_usd FROM request_logs ORDER BY request_id"))
            ).all()
    finally:
        await engine.dispose()

    costs = {row[0]: row[1] for row in rows}
    assert costs["req_openrouter_free"] == pytest.approx(0.0)
    assert costs["req_omniroute_free"] == pytest.approx(0.0)
    assert costs["req_omniroute_free_stack"] == pytest.approx(0.0)
    assert costs["req_omniroute_opaque_free"] == pytest.approx(0.0)
    assert costs["req_openai_free_name"] is None
    assert costs["req_omniroute_unknown"] is None


@pytest.mark.asyncio
async def test_sidecar_cost_backfill_downgrade_keeps_every_cost(tmp_path):
    """Rolling the backfill back must not blank costs the request path stored.

    The migration keeps no record of which rows it priced, so a reversal keyed
    on ``source`` would also erase costs written at insert time.
    """

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sidecar-cost-backfill-downgrade.sqlite'}"
    parent_revision = "20260612_000000_add_omniroute_sidecar_dashboard_settings"
    backfill_revision = "20260614_000000_backfill_openrouter_omniroute_request_log_costs"
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _costs() -> dict[str, float | None]:
        async with session_factory() as session:
            return dict((await session.execute(text("SELECT request_id, cost_usd FROM request_logs"))).all())

    try:
        async with session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, request_kind
                    )
                    VALUES
                      (NULL, 'req_backfilled', '2026-06-13 00:00:00',
                       'anthropic/claude-3.5-sonnet', 'openrouter_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', NULL, 'normal'),
                      (NULL, 'req_priced_at_insert', '2026-06-13 00:01:00',
                       'anthropic/claude-3.5-sonnet', 'omniroute_sidecar',
                       1000000, 1000000, 0, 0, 100, 'success', 42.5, 'normal')
                    """
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, backfill_revision, bootstrap_legacy=False))
        after_upgrade = await _costs()
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        after_downgrade = await _costs()
        await to_thread.run_sync(lambda: run_upgrade(db_url, backfill_revision, bootstrap_legacy=False))
        after_reupgrade = await _costs()
    finally:
        await engine.dispose()

    # The backfill prices rows from the live pricing table, so the fixture uses
    # an exact key of it: $3/1M input plus $15/1M output.
    assert after_upgrade["req_backfilled"] == pytest.approx(18.0)
    assert after_upgrade["req_priced_at_insert"] == pytest.approx(42.5)
    assert after_downgrade == after_upgrade
    assert after_reupgrade == after_upgrade


@pytest.mark.asyncio
async def test_sidecar_routing_migration_rewrites_every_settings_row_across_batches(tmp_path):
    """Upgrade and downgrade page through settings rows and still reach every one."""

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sidecar-routing-batches.sqlite'}"
    parent_revision = "20260614_020000_add_request_log_reference_cost"
    routing_revision = "20260618_040000_unify_sidecar_routing_settings"
    # More than two pages of the migration's 100-row batches.
    row_ids = list(range(1, 251))
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _prefixes() -> dict[int, tuple[object, object]]:
        async with session_factory() as session:
            rows = await session.execute(
                text(
                    "SELECT id, claude_sidecar_model_prefixes_json, openrouter_sidecar_model_prefixes_json "
                    "FROM dashboard_settings ORDER BY id"
                )
            )
            return {row[0]: (json.loads(row[1]), json.loads(row[2])) for row in rows}

    try:
        async with session_factory() as session:
            columns = [row[1] for row in await session.execute(text("PRAGMA table_info(dashboard_settings)"))]
            copied = ", ".join(column for column in columns if column != "id")
            for row_id in row_ids[1:]:
                await session.execute(
                    text(
                        f"INSERT INTO dashboard_settings (id, {copied}) "
                        f"SELECT :row_id, {copied} FROM dashboard_settings WHERE id = 1"
                    ),
                    {"row_id": row_id},
                )
            await session.execute(
                text(
                    "UPDATE dashboard_settings SET claude_sidecar_model_prefixes_json = :claude, "
                    "openrouter_sidecar_model_prefixes_json = :openrouter"
                ),
                {"claude": json.dumps(["Claude"]), "openrouter": json.dumps(["or-"])},
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, routing_revision, bootstrap_legacy=False))
        after_upgrade = await _prefixes()
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        after_downgrade = await _prefixes()
    finally:
        await engine.dispose()

    upgraded = (
        [
            {"prefix": "claude", "strip": False},
            {"prefix": "cp-", "strip": True},
            {"prefix": "cp_", "strip": True},
        ],
        [{"prefix": "or-", "strip": True}],
    )
    assert after_upgrade == {row_id: upgraded for row_id in row_ids}
    assert after_downgrade == {row_id: (["claude", "cp-", "cp_"], ["or-"]) for row_id in row_ids}


@pytest.mark.asyncio
async def test_claude_sidecar_prefix_default_migration_clears_the_startup_drift(tmp_path):
    """The column default matches ORM metadata again; stored prefixes are left alone."""

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-prefix-default.sqlite'}"
    parent_revision = "20261008_010000_add_claude_sidecar_usage_event_mutation_state"
    default_revision = "20261008_020000_restore_claude_sidecar_prefix_default"
    declared = [
        {"prefix": "claude", "strip": False},
        {"prefix": "cp-", "strip": True},
        {"prefix": "cp_", "strip": True},
    ]
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _insert_without_prefixes(row_id: int) -> object:
        """Copy settings row 1 but leave the prefix column to its server default."""

        async with session_factory() as session:
            columns = [row[1] for row in await session.execute(text("PRAGMA table_info(dashboard_settings)"))]
            copied = ", ".join(
                column for column in columns if column not in ("id", "claude_sidecar_model_prefixes_json")
            )
            await session.execute(
                text(
                    f"INSERT INTO dashboard_settings (id, {copied}) "
                    f"SELECT :row_id, {copied} FROM dashboard_settings WHERE id = 1"
                ),
                {"row_id": row_id},
            )
            await session.commit()
        return (await _stored_prefixes())[row_id]

    async def _stored_prefixes() -> dict[int, object]:
        async with session_factory() as session:
            rows = await session.execute(text("SELECT id, claude_sidecar_model_prefixes_json FROM dashboard_settings"))
            return {row[0]: json.loads(row[1]) for row in rows}

    async def _drift() -> tuple[str, ...]:
        return await to_thread.run_sync(lambda: check_schema_drift(db_url))

    def _sidecar_drift(items: tuple[str, ...]) -> tuple[str, ...]:
        """Keep only drift for the prefix column this revision repairs.

        ORM metadata always reflects head, so a database pinned at
        parent_revision also reports every later table and column. Those
        additions are irrelevant to the sidecar default under test.
        """
        return tuple(item for item in items if "claude_sidecar_model_prefixes_json" in item)

    try:
        drift = _sidecar_drift(await _drift())
        assert len(drift) == 1
        assert "'modify_default'" in drift[0]
        assert "claude_sidecar_model_prefixes_json" in drift[0]
        assert await _insert_without_prefixes(2) == []
        stored = await _stored_prefixes()
        assert stored[1] == declared

        await to_thread.run_sync(lambda: run_upgrade(db_url, default_revision, bootstrap_legacy=False))
        assert _sidecar_drift(await _drift()) == ()
        assert await _stored_prefixes() == stored
        assert await _insert_without_prefixes(3) == declared
        stored = await _stored_prefixes()

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await _stored_prefixes() == stored
        assert await _insert_without_prefixes(4) == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_request_log_reference_cost_column_added_and_nullable(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'reference-cost-column.sqlite'}"

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            cols = (await session.execute(text("PRAGMA table_info(request_logs)"))).all()
            by_name = {row[1]: row for row in cols}
            assert "reference_cost_usd" in by_name
            # PRAGMA notnull flag (index 3) == 0 means nullable.
            assert by_name["reference_cost_usd"][3] == 0

            # A row may persist a reference cost distinct from actual cost.
            await session.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        account_id, request_id, requested_at, model, source,
                        input_tokens, output_tokens, cached_input_tokens, reasoning_tokens,
                        latency_ms, status, cost_usd, reference_cost_usd, request_kind
                    )
                    VALUES (NULL, 'req_ref', '2026-06-14 02:00:00', 'vendor/model-x:free',
                            'openrouter_sidecar', 10000, 2000, 0, 0, 50, 'success',
                            0.0, 0.016, 'normal')
                    """
                )
            )
            await session.commit()
            row = (
                await session.execute(
                    text("SELECT cost_usd, reference_cost_usd FROM request_logs WHERE request_id = 'req_ref'")
                )
            ).one()
    finally:
        await engine.dispose()

    assert row[0] == pytest.approx(0.0)
    assert row[1] == pytest.approx(0.016)


@pytest.mark.asyncio
async def test_reset_credit_redeem_tables_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command as alembic_command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'reset-credit-redeem-tables.sqlite'}"
    revision = "20260713_070000_add_reset_credit_redeem_tables"
    parent_revision = "20260712_020000_add_api_key_usage_rollups"

    await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=True))

    async def _table_names() -> set[str]:
        engine = create_async_engine(db_url, future=True)
        try:
            async with engine.connect() as conn:
                rows = await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
                return {row[0] for row in rows}
        finally:
            await engine.dispose()

    upgraded_tables = await _table_names()
    assert "reset_credit_redeem_requests" in upgraded_tables
    assert "reset_credit_redeem_claims" in upgraded_tables

    await to_thread.run_sync(lambda: alembic_command.downgrade(_build_alembic_config(db_url), parent_revision))

    downgraded_tables = await _table_names()
    assert "reset_credit_redeem_requests" not in downgraded_tables
    assert "reset_credit_redeem_claims" not in downgraded_tables

    # Upgrading again after the downgrade must succeed (round-trip safety).
    await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
    assert "reset_credit_redeem_requests" in await _table_names()


@pytest.mark.asyncio
async def test_model_registry_snapshot_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'model-registry-snapshot.sqlite'}"
    parent_revision = "20260712_020000_add_api_key_usage_rollups"

    def _table_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        if not inspector.has_table("model_registry_snapshot"):
            return None
        return {column["name"] for column in inspector.get_columns("model_registry_snapshot")}

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            columns = await conn.run_sync(_table_state)
        assert columns == {"id", "schema_version", "content_hash", "payload", "refreshed_at", "leader_id"}

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            assert await conn.run_sync(_table_state) is None

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        async with engine.connect() as conn:
            assert await conn.run_sync(_table_state) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_model_context_window_overrides_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'model-context-window-overrides.sqlite'}"
    revision = "20260909_110000_model_context_window_overrides"

    def _table_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        if not inspector.has_table("model_context_window_overrides"):
            return None
        return {column["name"] for column in inspector.get_columns("model_context_window_overrides")}

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            columns = await conn.run_sync(_table_state)
        assert columns == {"slug", "context_window", "created_at", "updated_at"}
        # The migration never seeds rows from the environment dict.
        async with engine.connect() as conn:
            count = (await conn.execute(text("SELECT COUNT(*) FROM model_context_window_overrides"))).scalar_one()
        assert count == 0

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), f"{revision}-1"))
        async with engine.connect() as conn:
            assert await conn.run_sync(_table_state) is None

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        async with engine.connect() as conn:
            assert await conn.run_sync(_table_state) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_account_refresh_claims_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade creates the refresh-claim coordination table; downgrade drops it;
    a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'refresh-claims.sqlite'}"
    parent_revision = "20260713_020000_add_model_registry_snapshot"
    claim_revision = "20260713_040000_add_account_refresh_claims"

    async def _has_claims_table(engine) -> bool:
        async with engine.connect() as conn:
            result = await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'account_refresh_claims'")
            )
            return result.scalar_one_or_none() is not None

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert not await _has_claims_table(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, claim_revision, bootstrap_legacy=False))
        assert await _has_claims_table(engine)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert not await _has_claims_table(engine)

        # Single-head sanity: upgrading to "head" from the parent must pass
        # through the claim revision without a multi-head failure.
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert await _has_claims_table(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_oauth_flow_states_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade creates the OAuth flow-state coordination table; downgrade drops
    it; a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'oauth-flow-states.sqlite'}"
    parent_revision = "20260713_040000_add_account_refresh_claims"
    flow_revision = "20260714_000000_add_oauth_flow_states"

    async def _has_flow_table(engine) -> bool:
        async with engine.connect() as conn:
            result = await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'oauth_flow_states'")
            )
            return result.scalar_one_or_none() is not None

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert not await _has_flow_table(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, flow_revision, bootstrap_legacy=False))
        assert await _has_flow_table(engine)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert not await _has_flow_table(engine)

        # Single-head sanity: upgrading to "head" from the parent must pass
        # through the flow revision without a multi-head failure.
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert await _has_flow_table(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dashboard_retention_settings_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the nullable dashboard retention columns; downgrade drops
    them; a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-retention.sqlite'}"
    parent_revision = "20260716_000000_add_oauth_device_flow_slots"
    retention_revision = "20260716_010000_add_dashboard_retention_settings"
    column_names = ("request_log_retention_days", "usage_history_retention_days")

    async def _dashboard_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            return {row[1] for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert not set(column_names) & await _dashboard_columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, retention_revision, bootstrap_legacy=False))
        upgraded_columns = await _dashboard_columns(engine)
        assert set(column_names) <= upgraded_columns

        # The pre-existing (seeded) row keeps NULL (no dashboard override):
        # env aliases continue to apply, so historical deployments need no
        # backfill.
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT request_log_retention_days, usage_history_retention_days FROM dashboard_settings")
                )
            ).all()
            assert rows
            assert all(row == (None, None) for row in rows)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert not set(column_names) & await _dashboard_columns(engine)

        # Single-head sanity: upgrading to "head" from the parent must pass
        # through the retention revision without a multi-head failure.
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert set(column_names) <= await _dashboard_columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_request_log_conversation_id_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'request-log-conversation-id.sqlite'}"
    parent_revision = "20260717_000000_optimize_dashboard_hot_path_indexes"
    conversation_revision = "20260720_000000_add_request_log_conversation_id"

    async def _request_log_schema(engine) -> tuple[set[str], set[str]]:
        async with engine.connect() as conn:
            columns = {row[1] for row in await conn.execute(text("PRAGMA table_info('request_logs')"))}
            indexes = {row[1] for row in await conn.execute(text("PRAGMA index_list('request_logs')"))}
            return columns, indexes

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        columns, indexes = await _request_log_schema(engine)
        assert "conversation_id" not in columns
        assert "idx_logs_conversation_id" not in indexes

        await to_thread.run_sync(lambda: run_upgrade(db_url, conversation_revision, bootstrap_legacy=False))
        columns, indexes = await _request_log_schema(engine)
        assert "conversation_id" in columns
        assert "idx_logs_conversation_id" in indexes

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        columns, indexes = await _request_log_schema(engine)
        assert "idx_logs_conversation_id" not in indexes
        assert "conversation_id" not in columns
    finally:
        await engine.dispose()


_ORCAROUTER_REVISION = "20260825_000000_add_orcarouter_sidecar_dashboard_settings"
_ORCAROUTER_PARENT_REVISION = "20260818_000000_backfill_claude_opus_5_sonnet_5_costs"


@pytest.mark.asyncio
async def test_orcarouter_migration_leaves_existing_rows_without_an_active_prefix(tmp_path):
    """An upgrade of an existing deployment must not claim ``orcarouter/``.

    ``_validate_unique_sidecar_prefixes`` rejects a duplicate prefix regardless
    of ``enabled``, so backfilling this column would break the next settings PUT
    for any operator whose OmniRoute config already owns ``orcarouter/``.
    """

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'orcarouter-existing-row.sqlite'}"

    await to_thread.run_sync(lambda: run_upgrade(db_url, _ORCAROUTER_PARENT_REVISION, bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text("UPDATE dashboard_settings SET omniroute_sidecar_prefixes_json = :prefixes WHERE id = 1"),
                {"prefixes": '[{"prefix":"orcarouter/","strip":false}]'},
            )
            await session.commit()

        await to_thread.run_sync(lambda: run_upgrade(db_url, _ORCAROUTER_REVISION, bootstrap_legacy=False))

        async with session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT orcarouter_sidecar_model_prefixes_json, orcarouter_sidecar_enabled "
                        "FROM dashboard_settings WHERE id = 1"
                    )
                )
            ).one()
    finally:
        await engine.dispose()

    assert json.loads(str(row[0])) == []
    assert parse_sidecar_prefixes(str(row[0])) == ()
    assert row[1] in (False, 0)


@pytest.mark.asyncio
async def test_orcarouter_migration_seeds_a_parseable_prefix_on_a_fresh_install(tmp_path):
    """A fresh install seeds ``orcarouter/`` as valid, non-stripping JSON.

    The seed used to be embedded in a ``sa.text()`` literal, where SQLAlchemy
    read ``:false`` as a bind parameter and stored ``"strip"NULL`` - JSON that
    ``parse_sidecar_prefixes`` silently discards, leaving OrcaRouter unroutable.
    """

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'orcarouter-fresh-install.sqlite'}"

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=True))

    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            raw = (
                await session.execute(
                    text("SELECT orcarouter_sidecar_model_prefixes_json FROM dashboard_settings WHERE id = 1")
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert json.loads(str(raw)) == [{"prefix": "orcarouter/", "strip": False}]
    assert parse_sidecar_prefixes(str(raw)) == (SidecarPrefix(prefix="orcarouter/", strip=False),)


async def _fresh_install_orcarouter_prefix_json(tmp_path, name: str) -> str:
    db_url = f"sqlite+aiosqlite:///{tmp_path / name}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            raw = (
                await session.execute(
                    text("SELECT orcarouter_sidecar_model_prefixes_json FROM dashboard_settings WHERE id = 1")
                )
            ).scalar_one()
    finally:
        await engine.dispose()
    return str(raw)


@pytest.mark.asyncio
async def test_orcarouter_migration_seeds_the_default_prefix_when_the_env_var_is_absent(tmp_path, monkeypatch):
    """An unconfigured fresh install still gets the documented ``orcarouter/`` seed."""

    monkeypatch.delenv("CODEX_LB_ORCAROUTER_SIDECAR_MODEL_PREFIXES", raising=False)
    get_settings.cache_clear()
    try:
        raw = await _fresh_install_orcarouter_prefix_json(tmp_path, "orcarouter-seed-absent.sqlite")
    finally:
        get_settings.cache_clear()

    assert parse_sidecar_prefixes(raw) == (SidecarPrefix(prefix="orcarouter/", strip=False),)


@pytest.mark.asyncio
async def test_orcarouter_migration_honours_an_explicitly_empty_prefix_env_var(tmp_path, monkeypatch):
    """Clearing the variable must actually seed nothing on a real fresh install.

    A migration-managed install never reaches ``SettingsRepository.get_or_create``
    (migration 20260213 already inserted row id=1), so seeding an active
    ``orcarouter/`` here anyway would make the next settings PUT fail closed with
    400 ``sidecar_routing_conflict`` for the operator whose OmniRoute config owns
    that prefix - the documented escape hatch would not work.
    """

    monkeypatch.setenv("CODEX_LB_ORCAROUTER_SIDECAR_MODEL_PREFIXES", "")
    get_settings.cache_clear()
    try:
        raw = await _fresh_install_orcarouter_prefix_json(tmp_path, "orcarouter-seed-empty.sqlite")
    finally:
        get_settings.cache_clear()

    assert json.loads(raw) == []
    assert parse_sidecar_prefixes(raw) == ()

    # The same uniqueness gate the settings PUT runs now accepts OmniRoute
    # claiming ``orcarouter/``.
    _validate_unique_sidecar_prefixes(
        (
            ("OrcaRouter", list(parse_sidecar_prefixes(raw))),
            ("OmniRoute", [SidecarPrefix(prefix="orcarouter/", strip=False)]),
        )
    )


@pytest.mark.asyncio
async def test_usage_history_bulk_covering_indexes_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'usage-history-bulk-covering.sqlite'}"
    parent_revision = "20260730_000000_add_api_key_fair_share_threshold"
    covering_revision = "20260806_020000_add_usage_history_bulk_covering_indexes"
    covering_indexes = {
        "idx_usage_window_account_time_covering",
        "idx_usage_window_raw_account_time_covering",
    }

    async def _usage_history_indexes(engine) -> set[str]:
        async with engine.connect() as conn:
            return {row[1] for row in await conn.execute(text("PRAGMA index_list('usage_history')"))}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        indexes = await _usage_history_indexes(engine)
        assert not (covering_indexes & indexes)

        await to_thread.run_sync(lambda: run_upgrade(db_url, covering_revision, bootstrap_legacy=False))
        indexes = await _usage_history_indexes(engine)
        assert covering_indexes <= indexes

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        indexes = await _usage_history_indexes(engine)
        assert not (covering_indexes & indexes)

        # Idempotent re-upgrade (IF NOT EXISTS tolerates pre-created indexes).
        await to_thread.run_sync(lambda: run_upgrade(db_url, covering_revision, bootstrap_legacy=False))
        indexes = await _usage_history_indexes(engine)
        assert covering_indexes <= indexes
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only invalid covering-index repair test",
)
async def test_usage_history_covering_index_migration_repairs_invalid_leftover_postgresql(db_setup):
    """An invalid leftover from an interrupted CREATE INDEX CONCURRENTLY is rebuilt.

    ``IF NOT EXISTS`` alone would silently accept an invalid same-named index,
    leaving the bulk fetch without a usable covering index. Pins the repair
    probe: step the schema back below the covering revision, plant a decoy
    key-only index marked invalid (exactly what an interrupted concurrent
    build leaves behind), and assert the re-applied migration replaces it
    with a valid covering index.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config

    parent_revision = "20260730_000000_add_api_key_fair_share_threshold"
    index_name = "idx_usage_window_account_time_covering"

    await run_startup_migrations(_DATABASE_URL)
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent_revision))

    async with SessionLocal() as session:
        await session.execute(text(f"CREATE INDEX {index_name} ON usage_history (account_id)"))
        await session.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"),
            {"name": index_name},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        indisvalid = (
            await session.execute(
                text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": index_name},
            )
        ).scalar_one()
        indexdef = (
            await session.execute(
                text("SELECT pg_get_indexdef(CAST(:name AS regclass))"),
                {"name": index_name},
            )
        ).scalar_one()

    assert indisvalid is True
    assert "INCLUDE" in indexdef  # rebuilt as the covering index, not the accepted decoy


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only autovacuum reloptions test",
)
async def test_usage_history_autovacuum_tuning_migration_sets_and_resets_reloptions_postgresql(db_setup):
    """The autovacuum tuning revision round-trips and tolerates manual pre-application.

    ``usage_history`` is append-heavy, so a stale visibility map silently
    degrades the covering indexes' index-only scans into per-row heap
    fetches. Pins that the migration sets the insert-driven autovacuum
    parameters, that downgrade resets them, and that re-applying over a
    deployment that already carries the identical manual ``ALTER TABLE``
    (the reference deployment's hotfix) is harmless.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config

    parent_revision = "20260806_020000_add_usage_history_bulk_covering_indexes"
    expected_options = {
        "autovacuum_vacuum_insert_scale_factor=0.02",
        "autovacuum_vacuum_insert_threshold=50000",
        "autovacuum_analyze_scale_factor=0.02",
    }

    async def _usage_history_reloptions() -> set[str]:
        async with SessionLocal() as session:
            options = (
                await session.execute(text("SELECT reloptions FROM pg_class WHERE relname = 'usage_history'"))
            ).scalar_one()
            return set(options or ())

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION
    assert expected_options <= await _usage_history_reloptions()

    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent_revision))
    assert not (expected_options & await _usage_history_reloptions())

    # Simulate the reference deployment's manual hotfix, then re-apply the
    # migration on top of it: ALTER TABLE ... SET is idempotent.
    async with SessionLocal() as session:
        await session.execute(
            text(
                "ALTER TABLE usage_history SET ("
                "autovacuum_vacuum_insert_scale_factor = 0.02, "
                "autovacuum_vacuum_insert_threshold = 50000, "
                "autovacuum_analyze_scale_factor = 0.02)"
            )
        )
        await session.commit()

    rerun = await run_startup_migrations(_DATABASE_URL)
    assert rerun.current_revision == _HEAD_REVISION
    assert expected_options <= await _usage_history_reloptions()


@pytest.mark.asyncio
async def test_account_pending_deletion_migration_upgrade_and_downgrade(tmp_path):
    """Round-trip the pending-deletion marker migration through Alembic:
    parent -> revision adds the two guarded marker columns and the partial
    queue index, downgrade removes all three, the guarded upgrade tolerates
    pre-existing columns, and an upgrade to head proves the revision sits on
    the single-head path."""
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'account-pending-deletion.sqlite'}"
    parent_revision = "20260812_120000_add_sticky_abandonment_scope"
    pending_deletion_revision = "20260816_000000_add_account_pending_deletion"
    marker_columns = {"delete_requested_at", "delete_history_requested"}
    index_name = "idx_accounts_delete_requested_at"

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        columns = {column["name"] for column in inspector.get_columns("accounts")}
        indexes = {index["name"] for index in inspector.get_indexes("accounts")}
        return {"columns": columns & marker_columns, "index_present": index_name in indexes}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": set(), "index_present": False}

        await to_thread.run_sync(lambda: run_upgrade(db_url, pending_deletion_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": marker_columns, "index_present": True}

        # Downgrade refuses while a deletion is queued: the marker columns are
        # the queue's only durable state, and dropping them would silently
        # abandon an acknowledged deletion.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, codex_installation_id, email, plan_type, "
                    "access_token_encrypted, refresh_token_encrypted, id_token_encrypted, "
                    "last_refresh, status, delete_requested_at, delete_history_requested) "
                    "VALUES ('acc_mig_pending', 'install-mig-pending', 'mig@example.com', 'plus', "
                    "X'00', X'00', X'00', '2026-08-16 00:00:00', 'deactivated', "
                    "'2026-08-16 00:00:00', 0)"
                )
            )
        with pytest.raises(Exception, match="queued for"):
            await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": marker_columns, "index_present": True}
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM accounts WHERE id = 'acc_mig_pending'"))

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": set(), "index_present": False}

        # Guarded upgrade: a database where the columns already exist (e.g. a
        # pre-merge build of this revision) must upgrade cleanly and still
        # create the missing index.
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE accounts ADD COLUMN delete_requested_at DATETIME"))
        await to_thread.run_sync(lambda: run_upgrade(db_url, pending_deletion_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": marker_columns, "index_present": True}

        # Single-head path: upgrading to head from here must succeed and keep
        # the marker schema in place.
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {"columns": marker_columns, "index_present": True}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_account_plan_downgrade_observations_migration_upgrade_and_downgrade(tmp_path):
    """Round-trip the plan-downgrade evidence migration through Alembic itself.

    The store tests build their schema through ``Base.metadata.create_all``, so
    only this test executes the revision's ``upgrade`` and ``downgrade``
    functions: parent -> revision creates the table with the expected shape,
    downgrade removes it, the guarded upgrade tolerates a database where a
    pre-merge build of this same revision already created the table, and a
    final upgrade to ``head`` proves the re-parented revision sits on the
    single-head path.
    """
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'plan-downgrade-observations.sqlite'}"
    parent_revision = "20260803_000000_merge_http_bridge_recovery_and_capability_lineage_heads"
    observations_revision = "20260726_000000_add_account_plan_downgrade_observations"
    table_name = "account_plan_downgrade_observations"
    expected_columns = {
        "account_id",
        "observations",
        "credential_fingerprint",
        "observed_plan_type",
        "first_observed_at",
        "last_observed_at",
    }

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        present = inspector.has_table(table_name)
        return {
            "present": present,
            "columns": ({column["name"] for column in inspector.get_columns(table_name)} if present else set()),
            "pk": (inspector.get_pk_constraint(table_name)["constrained_columns"] if present else None),
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert not state["present"]

        await to_thread.run_sync(lambda: run_upgrade(db_url, observations_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["present"]
        assert state["columns"] == expected_columns
        assert state["pk"] == ["account_id"]

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert not state["present"]

        # Guarded upgrade: a database where a pre-merge build of this same
        # revision already created the table must upgrade cleanly without a
        # second CREATE TABLE.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE account_plan_downgrade_observations ("
                    "account_id VARCHAR NOT NULL, observations INTEGER NOT NULL, "
                    "credential_fingerprint VARCHAR(64) NOT NULL, observed_plan_type VARCHAR NOT NULL, "
                    "first_observed_at DATETIME NOT NULL, last_observed_at DATETIME NOT NULL, "
                    "PRIMARY KEY (account_id))"
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, observations_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["present"]
        assert state["columns"] == expected_columns

        # The revision must sit on the single-head path: upgrading to head
        # from here succeeds without a divergent-heads error and leaves the
        # table in place.
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["present"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_request_usage_time_rollups_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'request-usage-time-rollups.sqlite'}"
    parent_revision = "20260722_000000_backfill_request_log_useragent_families"
    rollups_revision = "20260724_000000_add_request_usage_time_rollups"
    rollup_tables = (
        "request_usage_hourly_rollups",
        "request_usage_hourly_error_rollups",
        "request_demand_quarter_rollups",
    )

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        return {
            "tables": {name for name in rollup_tables if inspector.has_table(name)},
            "state_columns": {column["name"] for column in inspector.get_columns("account_usage_rollup_state")},
            "hourly_pk": (
                inspector.get_pk_constraint("request_usage_hourly_rollups")["constrained_columns"]
                if inspector.has_table("request_usage_hourly_rollups")
                else None
            ),
            "quarter_pk": (
                inspector.get_pk_constraint("request_demand_quarter_rollups")["constrained_columns"]
                if inspector.has_table("request_demand_quarter_rollups")
                else None
            ),
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["tables"] == set()
        assert "hourly_folded_through" not in state["state_columns"]

        await to_thread.run_sync(lambda: run_upgrade(db_url, rollups_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["tables"] == set(rollup_tables)
        assert "hourly_folded_through" in state["state_columns"]
        assert state["hourly_pk"] == [
            "bucket_epoch",
            "account_id",
            "api_key_id",
            "model",
            "service_tier",
            "request_kind",
            "is_deleted",
        ]
        quarter_pk = [
            "slot_epoch",
            "account_id",
            "api_key_id",
            "model",
            "reasoning_effort",
            "request_kind",
            "status",
            "is_deleted",
        ]
        assert state["quarter_pk"] == quarter_pk

        # The migration-seeded fold-state row (older revision) must have been
        # backfilled to the epoch by the new column's server default, without
        # touching the lifetime watermark.
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT folded_through, hourly_folded_through FROM account_usage_rollup_state WHERE id = 1")
                )
            ).one()
        assert str(row[1]).startswith("1970-01-01")

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["tables"] == set()
        assert "hourly_folded_through" not in state["state_columns"]

        # Guarded upgrade against the PRE-MERGE quarter shape (an unreleased
        # revision of this same migration created it without the fine-grain
        # planner dimensions): the upgrade must rebuild the table to the new
        # shape and reset the hourly watermark so the fold repopulates it.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE request_demand_quarter_rollups ("
                    "slot_epoch BIGINT NOT NULL, account_id VARCHAR NOT NULL DEFAULT '', "
                    "request_kind VARCHAR NOT NULL, is_deleted BOOLEAN NOT NULL DEFAULT 0, "
                    "request_count BIGINT NOT NULL DEFAULT 0, input_tokens BIGINT NOT NULL DEFAULT 0, "
                    "output_or_reasoning_tokens BIGINT NOT NULL DEFAULT 0, "
                    "cached_input_tokens BIGINT NOT NULL DEFAULT 0, cost_usd FLOAT NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (slot_epoch, account_id, request_kind, is_deleted))"
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, rollups_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["tables"] == set(rollup_tables)
        assert "hourly_folded_through" in state["state_columns"]
        assert state["quarter_pk"] == quarter_pk

        # Guarded upgrade against the PRE-MERGE ''-sentinel ENCODING (an
        # unreleased revision declared DEFAULT '' on the dimension columns
        # and stored NULL dimensions as '', colliding with legitimate
        # empty-string values): the upgrade must rebuild the tables empty and
        # reset the hourly watermark so the fold re-encodes from raw.
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        # (Fresh connect between the thread-side alembic op and the next
        # async DDL, matching the other legs: asserts the downgrade landed
        # and refreshes the pooled connection's schema snapshot.)
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["tables"] == set()
        assert "hourly_folded_through" not in state["state_columns"]
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE account_usage_rollup_state ADD COLUMN hourly_folded_through DATETIME "
                    "NOT NULL DEFAULT '2025-07-01 00:00:00'"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE request_demand_quarter_rollups ("
                    "slot_epoch BIGINT NOT NULL, account_id VARCHAR NOT NULL DEFAULT '', "
                    "api_key_id VARCHAR NOT NULL DEFAULT '', model VARCHAR NOT NULL, "
                    "reasoning_effort VARCHAR NOT NULL DEFAULT '', request_kind VARCHAR NOT NULL, "
                    "status VARCHAR NOT NULL, is_deleted BOOLEAN NOT NULL DEFAULT 0, "
                    "request_count BIGINT NOT NULL DEFAULT 0, input_tokens BIGINT NOT NULL DEFAULT 0, "
                    "output_or_reasoning_tokens BIGINT NOT NULL DEFAULT 0, "
                    "cached_input_tokens BIGINT NOT NULL DEFAULT 0, cost_usd FLOAT NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (slot_epoch, account_id, api_key_id, model, reasoning_effort, request_kind, "
                    "status, is_deleted))"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO request_demand_quarter_rollups "
                    "(slot_epoch, account_id, api_key_id, model, reasoning_effort, request_kind, status, is_deleted, "
                    "request_count) VALUES (900, 'acc', '', 'gpt-5.1-codex', '', 'normal', 'success', 0, 3)"
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, rollups_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
            stale_encoded = (
                await conn.execute(text("SELECT COUNT(*) FROM request_demand_quarter_rollups"))
            ).scalar_one()
            watermark = (
                await conn.execute(text("SELECT hourly_folded_through FROM account_usage_rollup_state WHERE id = 1"))
            ).scalar_one()
        assert state["tables"] == set(rollup_tables)
        assert state["quarter_pk"] == quarter_pk
        assert stale_encoded == 0
        assert str(watermark).startswith("1970-01-01")

        # Guarded upgrade with the CURRENT shape already present (no
        # dimension-column defaults): inspector guards must skip (not
        # rebuild) existing objects, preserving table contents.
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE request_demand_quarter_rollups ("
                    "slot_epoch BIGINT NOT NULL, account_id VARCHAR NOT NULL, "
                    "api_key_id VARCHAR NOT NULL, model VARCHAR NOT NULL, "
                    "reasoning_effort VARCHAR NOT NULL, request_kind VARCHAR NOT NULL, "
                    "status VARCHAR NOT NULL, is_deleted BOOLEAN NOT NULL DEFAULT 0, "
                    "request_count BIGINT NOT NULL DEFAULT 0, input_tokens BIGINT NOT NULL DEFAULT 0, "
                    "output_or_reasoning_tokens BIGINT NOT NULL DEFAULT 0, "
                    "cached_input_tokens BIGINT NOT NULL DEFAULT 0, cost_usd FLOAT NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (slot_epoch, account_id, api_key_id, model, reasoning_effort, request_kind, "
                    "status, is_deleted))"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO request_demand_quarter_rollups "
                    "(slot_epoch, account_id, api_key_id, model, reasoning_effort, request_kind, status, is_deleted, "
                    "request_count) VALUES (900, 'acc', '', 'gpt-5.1-codex', '', 'normal', 'success', 0, 3)"
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, rollups_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
            survivor = (
                await conn.execute(text("SELECT request_count FROM request_demand_quarter_rollups"))
            ).scalar_one()
        assert state["tables"] == set(rollup_tables)
        assert state["quarter_pk"] == quarter_pk
        assert survivor == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stamped_merge_rollup_repair_downgrade_preserves_schema(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'stamped-merge-rollup-repair.sqlite'}"
    merge_revision = "20260724_000000_merge_request_log_schema_heads"
    final_revision = "20260728_000000_merge_pending_tool_calls_and_rollup_repair_heads"
    rollup_tables = {
        "request_usage_hourly_rollups",
        "request_usage_hourly_error_rollups",
        "request_demand_quarter_rollups",
    }

    await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), merge_revision))
    # The stamped deployment path already has this durable bridge table.  Keep
    # the fixture representative so the pending-tool-call migration can alter
    # it just as it does on a real deployed database.
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE http_bridge_sessions (
                        id VARCHAR(36) PRIMARY KEY,
                        session_key_kind VARCHAR(64) NOT NULL,
                        session_key_value TEXT NOT NULL,
                        session_key_hash VARCHAR(64) NOT NULL,
                        api_key_scope VARCHAR(255) NOT NULL,
                        owner_instance_id VARCHAR(255),
                        owner_process_epoch VARCHAR(64),
                        owner_epoch INTEGER NOT NULL DEFAULT 0,
                        lease_expires_at DATETIME,
                        state VARCHAR(16) NOT NULL DEFAULT 'active',
                        account_id VARCHAR,
                        model VARCHAR,
                        service_tier VARCHAR,
                        latest_turn_state TEXT,
                        latest_response_id TEXT,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        last_seen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        closed_at DATETIME
                    )
                    """
                )
            )
    finally:
        await engine.dispose()
    await to_thread.run_sync(lambda: run_upgrade(db_url, final_revision, bootstrap_legacy=False))

    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda sync_conn: set(sa_inspect(sync_conn).get_table_names()))
        assert rollup_tables <= tables

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), merge_revision))
        async with engine.connect() as conn:
            tables_after_downgrade = await conn.run_sync(lambda sync_conn: set(sa_inspect(sync_conn).get_table_names()))
        assert rollup_tables <= tables_after_downgrade
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_quota_warmup_claim_expiry_migration_upgrade_and_downgrade(tmp_path):
    from datetime import datetime, timezone

    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'quota-warmup-claim-expiry.sqlite'}"
    parent_revision = "20260828_000000_add_accounts_chatgpt_identity_index"
    claim_revision = "20260830_000000_add_quota_warmup_claim_expiry"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            # A claim that could still be mid-probe when the migration runs
            # (claim stamp = now) and one whose claim stamp is older than any
            # probe can run (genuinely stranded by a crash).
            await conn.execute(
                text(
                    """
                    INSERT INTO quota_planner_decisions (
                        id, mode, action, account_id, scheduled_at, executed_at,
                        score, reason, forecast_snapshot_hash, state_before_json,
                        state_after_json, status, idempotency_key, created_at
                    ) VALUES (
                        'warmup-legacy-executing', 'auto', 'warmup', 'acc-legacy', NULL, NULL,
                        0.0, 'legacy_executing', NULL, NULL,
                        NULL, 'executing', 'legacy-warmup-claim', CURRENT_TIMESTAMP
                    ), (
                        'warmup-legacy-stranded', 'auto', 'warmup', 'acc-legacy', NULL,
                        '2026-01-01 00:00:00.000000',
                        0.0, 'legacy_executing', NULL, NULL,
                        NULL, 'executing', 'legacy-warmup-claim-stranded', '2026-01-01 00:00:00.000000'
                    )
                    """
                )
            )
    finally:
        await engine.dispose()

    await to_thread.run_sync(lambda: run_upgrade(db_url, claim_revision, bootstrap_legacy=False))

    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            columns = await conn.run_sync(
                lambda sync_conn: {
                    column["name"] for column in sa_inspect(sync_conn).get_columns("quota_planner_decisions")
                }
            )
            live_lease = (
                await conn.execute(
                    text("SELECT lease_expires_at FROM quota_planner_decisions WHERE id = 'warmup-legacy-executing'")
                )
            ).scalar_one()
            stranded_lease = (
                await conn.execute(
                    text("SELECT lease_expires_at FROM quota_planner_decisions WHERE id = 'warmup-legacy-stranded'")
                )
            ).scalar_one()
        assert "lease_expires_at" in columns
        # A possibly-live legacy claim keeps a conservative execution window:
        # its backfilled lease must still be in the future so a concurrent
        # pre-migration probe is not reclaimed (and duplicated) mid-flight.
        assert live_lease is not None
        assert datetime.fromisoformat(str(live_lease)) > datetime.now(timezone.utc).replace(tzinfo=None)
        # A claim stamped long before the migration is already expired and
        # recoverable on the next scheduler sweep.
        assert stranded_lease is not None
        assert datetime.fromisoformat(str(stranded_lease)) <= datetime.now(timezone.utc).replace(tzinfo=None)

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            columns_after = await conn.run_sync(
                lambda sync_conn: {
                    column["name"] for column in sa_inspect(sync_conn).get_columns("quota_planner_decisions")
                }
            )
        assert "lease_expires_at" not in columns_after
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_conversation_presence_rollup_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'conversation-presence-rollup.sqlite'}"
    parent_revision = "20260806_000000_add_additional_usage_alias_probe_indexes"
    rollup_revision = "20260806_010000_add_conversation_presence_rollup"
    table = "request_conversation_hourly_rollups"

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        return {
            "has_table": inspector.has_table(table),
            "state_columns": {column["name"] for column in inspector.get_columns("account_usage_rollup_state")},
            "pk": (inspector.get_pk_constraint(table)["constrained_columns"] if inspector.has_table(table) else None),
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert not state["has_table"]
        assert "conversation_folded_through" not in state["state_columns"]

        await to_thread.run_sync(lambda: run_upgrade(db_url, rollup_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["has_table"]
        assert "conversation_folded_through" in state["state_columns"]
        assert state["pk"] == ["bucket_epoch", "conversation_id", "account_id", "is_deleted"]

        # The migration-seeded fold-state row (older revision) must have been
        # backfilled to the epoch by the new column's server default — the
        # satellite starts its own from-zero backfill — without touching the
        # lifetime or hourly watermarks.
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT hourly_folded_through, conversation_folded_through "
                        "FROM account_usage_rollup_state WHERE id = 1"
                    )
                )
            ).one()
        assert str(row[1]).startswith("1970-01-01")

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert not state["has_table"]
        assert "conversation_folded_through" not in state["state_columns"]

        # Idempotent re-upgrade.
        await to_thread.run_sync(lambda: run_upgrade(db_url, rollup_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state["has_table"]
        assert "conversation_folded_through" in state["state_columns"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_file_account_pins_migration_upgrade_and_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'file-account-pins.sqlite'}"
    parent_revision = "20260806_000000_add_anonymous_telemetry"
    pin_revision = "20260813_000000_add_file_account_pins"

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        if not inspector.has_table("file_account_pins"):
            return None
        columns = inspector.get_columns("file_account_pins")
        file_id_column = next(column for column in columns if column["name"] == "file_id")
        return {
            "columns": {column["name"] for column in columns},
            "file_id_length": file_id_column["type"].length,
            "primary_key": inspector.get_pk_constraint("file_account_pins")["constrained_columns"],
            "indexes": {index["name"] for index in inspector.get_indexes("file_account_pins")},
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is None

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
        assert state == {
            "columns": {"file_id", "account_id", "expires_at"},
            "file_id_length": None,
            "primary_key": ["file_id"],
            "indexes": {"ix_file_account_pins_expires_at"},
        }

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is None

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_opus_5_5_full_model_pin_appends_and_downgrades(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-opus-5-5-full-model.sqlite'}"
    parent_revision = "20260919_000000_add_openai_compat_endpoints"
    pin_revision = "20260923_000000_pin_claude_opus_5_5_full_model"
    original = '["claude-opus-5","claude-fable-5-1"]'
    pinned = '["claude-opus-5","claude-fable-5-1","claude-opus-5-5"]'

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": original},
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owned = (await conn.execute(text("SELECT settings_id FROM claude_opus_5_5_pin_ownership"))).scalar_one()
        assert stored == pinned
        assert owned == 1

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == pinned

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert json.loads(stored) == ["claude-opus-5", "claude-fable-5-1"]
        async with engine.connect() as conn:
            ownership = (
                await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'claude_opus_5_5_pin_ownership'"
                    )
                )
            ).first()
        assert ownership is None

        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-opus-5","Claude-Opus-5-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-opus-5","Claude-Opus-5-5"]'

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-opus-5","Claude-Opus-5-5"]'

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": "not-json"},
            )
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == "not-json"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_opus_5_5_pin_replays_over_its_own_ownership_table(tmp_path):
    """The legacy-revision remap re-runs migrations the schema already has.

    ``run_upgrade`` rewinds ``alembic_version`` to a remapped ancestor and
    upgrades again, so every revision above that ancestor must be a no-op on a
    schema that already carries it. The pin revision creates a table; a second
    pass must neither fail on it nor register a second owner for the row, and
    must not re-add a pin the operator removed after the first pass.
    """

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-opus-5-5-replay.sqlite'}"
    parent_revision = "20260919_000000_add_openai_compat_endpoints"
    pin_revision = "20260923_000000_pin_claude_opus_5_5_full_model"

    await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            pinned = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_opus_5_5_pin_ownership"))).scalar_one()
        assert "claude-opus-5-5" in json.loads(pinned)
        assert owners == 1

        async def replay() -> tuple[str, int]:
            # Rewind only the bookkeeping, exactly like the remap does, then
            # upgrade again over the schema the earlier pass left behind.
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            result = await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
            assert result.current_revision == pin_revision
            async with engine.connect() as conn:
                stored = (
                    await conn.execute(
                        text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1")
                    )
                ).scalar_one()
                owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_opus_5_5_pin_ownership"))).scalar_one()
            return stored, owners

        assert await replay() == (pinned, 1)

        # The operator drops the pin after the first pass; a replay keeps it dropped.
        unpinned = json.dumps([model for model in json.loads(pinned) if model != "claude-opus-5-5"])
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": unpinned},
            )
        assert await replay() == (unpinned, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_opus_5_5_pin_readded_by_the_operator_survives_downgrade(tmp_path):
    """A pin the operator removed and then added back is theirs, not the migration's.

    Downgrade removes ``claude-opus-5-5`` from rows listed in the ownership
    table, and a replayed upgrade skips them. A save that re-adds the pin must
    drop that row, or downgrade removes the operator's pin. A save that drops
    the pin must keep it, or a replay pins the row again.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config
    from app.modules.settings.repository import SettingsRepository

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-opus-5-5-readded.sqlite'}"
    parent_revision = "20260919_000000_add_openai_compat_endpoints"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def stored_models() -> list[str]:
        async with engine.connect() as conn:
            raw = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        return json.loads(raw)

    async def save_models(models: list[str]) -> None:
        async with sessions() as session:
            await SettingsRepository(session).update(claude_sidecar_full_models_json=json.dumps(models))

    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-opus-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert await stored_models() == ["claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]

        async def owners() -> int:
            async with engine.connect() as conn:
                return (await conn.execute(text("SELECT COUNT(*) FROM claude_opus_5_5_pin_ownership"))).scalar_one()

        async def replay() -> None:
            # Rewind only the bookkeeping, as the legacy-revision remap does.
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        # A save that keeps the pin keeps the migration's ownership.
        await save_models(["claude-opus-5", "claude-opus-5-5"])
        assert await owners() == 1

        # The operator drops the pin: a replay must not put it back.
        await save_models(["claude-opus-5"])
        await replay()
        assert await stored_models() == ["claude-opus-5"]

        # The operator adds it back: the pin is now theirs.
        await save_models(["claude-opus-5", "Claude-Opus-5-5"])
        assert await owners() == 0
        await replay()
        assert await stored_models() == ["claude-opus-5", "Claude-Opus-5-5"]

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await stored_models() == ["claude-opus-5", "Claude-Opus-5-5"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_sonnet_5_5_full_model_pin_appends_and_downgrades(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-sonnet-5-5-full-model.sqlite'}"
    parent_revision = "20260925_010000_add_api_key_rate_limit_payment_required"
    pin_revision = "20260928_000000_pin_claude_sonnet_5_5_full_model"
    original = '["claude-opus-5","claude-sonnet-5"]'
    pinned = '["claude-opus-5","claude-sonnet-5","claude-sonnet-5-5"]'

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": original},
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owned = (await conn.execute(text("SELECT settings_id FROM claude_sonnet_5_5_pin_ownership"))).scalar_one()
        assert stored == pinned
        assert owned == 1

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == pinned

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert json.loads(stored) == ["claude-opus-5", "claude-sonnet-5"]
        async with engine.connect() as conn:
            ownership = (
                await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'claude_sonnet_5_5_pin_ownership'"
                    )
                )
            ).first()
        assert ownership is None

        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-sonnet-5","Claude-Sonnet-5-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-sonnet-5","Claude-Sonnet-5-5"]'

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-sonnet-5","Claude-Sonnet-5-5"]'

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": "not-json"},
            )
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == "not-json"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_sonnet_5_5_pin_replays_over_its_own_ownership_table(tmp_path):
    """The legacy-revision remap re-runs migrations the schema already has.

    A second pass must neither fail on the ownership table nor re-add a pin
    the operator removed after the first pass.
    """

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-sonnet-5-5-replay.sqlite'}"
    parent_revision = "20260925_010000_add_api_key_rate_limit_payment_required"
    pin_revision = "20260928_000000_pin_claude_sonnet_5_5_full_model"

    await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            pinned = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_sonnet_5_5_pin_ownership"))).scalar_one()
        assert "claude-sonnet-5-5" in json.loads(pinned)
        assert owners == 1

        async def replay() -> tuple[str, int]:
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            result = await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
            assert result.current_revision == pin_revision
            async with engine.connect() as conn:
                stored = (
                    await conn.execute(
                        text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1")
                    )
                ).scalar_one()
                owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_sonnet_5_5_pin_ownership"))).scalar_one()
            return stored, owners

        assert await replay() == (pinned, 1)

        unpinned = json.dumps([model for model in json.loads(pinned) if model != "claude-sonnet-5-5"])
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": unpinned},
            )
        assert await replay() == (unpinned, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_sonnet_5_5_pin_readded_by_the_operator_survives_downgrade(tmp_path):
    """A pin the operator removed and then added back is theirs, not the migration's.

    Upgrades run to head: SettingsRepository maps every current settings column.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config
    from app.modules.settings.repository import SettingsRepository

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-sonnet-5-5-readded.sqlite'}"
    parent_revision = "20260925_010000_add_api_key_rate_limit_payment_required"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def stored_models() -> list[str]:
        async with engine.connect() as conn:
            raw = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        return json.loads(raw)

    async def save_models(models: list[str]) -> None:
        async with sessions() as session:
            await SettingsRepository(session).update(claude_sidecar_full_models_json=json.dumps(models))

    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-sonnet-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert await stored_models() == ["claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-5-5"]

        async def owners() -> int:
            async with engine.connect() as conn:
                return (await conn.execute(text("SELECT COUNT(*) FROM claude_sonnet_5_5_pin_ownership"))).scalar_one()

        async def replay() -> None:
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        await save_models(["claude-sonnet-5", "claude-sonnet-5-5"])
        assert await owners() == 1

        await save_models(["claude-sonnet-5"])
        await replay()
        assert await stored_models() == ["claude-sonnet-5"]

        await save_models(["claude-sonnet-5", "Claude-Sonnet-5-5"])
        assert await owners() == 0
        await replay()
        assert await stored_models() == ["claude-sonnet-5", "Claude-Sonnet-5-5"]

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await stored_models() == ["claude-sonnet-5", "Claude-Sonnet-5-5"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_haiku_5_5_full_model_pin_appends_and_downgrades(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-haiku-5-5-full-model.sqlite'}"
    parent_revision = "20261005_000000_add_full_model_stars"
    pin_revision = "20261007_000000_pin_claude_haiku_5_5_full_model"
    original = '["claude-opus-5","claude-sonnet-5"]'
    pinned = '["claude-opus-5","claude-sonnet-5","claude-haiku-5-5"]'

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": original},
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owned = (await conn.execute(text("SELECT settings_id FROM claude_haiku_5_5_pin_ownership"))).scalar_one()
        assert stored == pinned
        assert owned == 1

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == pinned

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert json.loads(stored) == ["claude-opus-5", "claude-sonnet-5"]
        async with engine.connect() as conn:
            ownership = (
                await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'claude_haiku_5_5_pin_ownership'"
                    )
                )
            ).first()
        assert ownership is None

        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-sonnet-5","Claude-Haiku-5-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-sonnet-5","Claude-Haiku-5-5"]'

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == '["claude-sonnet-5","Claude-Haiku-5-5"]'

        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": "not-json"},
            )
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert stored == "not-json"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_haiku_5_5_pin_replays_over_its_own_ownership_table(tmp_path):
    """The legacy-revision remap re-runs migrations the schema already has.

    A second pass must neither fail on the ownership table nor re-add a pin
    the operator removed after the first pass.
    """

    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-haiku-5-5-replay.sqlite'}"
    parent_revision = "20261005_000000_add_full_model_stars"
    pin_revision = "20261007_000000_pin_claude_haiku_5_5_full_model"

    await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            pinned = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_haiku_5_5_pin_ownership"))).scalar_one()
        assert "claude-haiku-5-5" in json.loads(pinned)
        assert owners == 1

        async def replay() -> tuple[str, int]:
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            result = await to_thread.run_sync(lambda: run_upgrade(db_url, pin_revision, bootstrap_legacy=False))
            assert result.current_revision == pin_revision
            async with engine.connect() as conn:
                stored = (
                    await conn.execute(
                        text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1")
                    )
                ).scalar_one()
                owners = (await conn.execute(text("SELECT COUNT(*) FROM claude_haiku_5_5_pin_ownership"))).scalar_one()
            return stored, owners

        assert await replay() == (pinned, 1)

        unpinned = json.dumps([model for model in json.loads(pinned) if model != "claude-haiku-5-5"])
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": unpinned},
            )
        assert await replay() == (unpinned, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_claude_haiku_5_5_pin_readded_by_the_operator_survives_downgrade(tmp_path):
    """A pin the operator removed and then added back is theirs, not the migration's.

    Upgrades run to head: SettingsRepository maps every current settings column.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config
    from app.modules.settings.repository import SettingsRepository

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'claude-haiku-5-5-readded.sqlite'}"
    parent_revision = "20261005_000000_add_full_model_stars"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def stored_models() -> list[str]:
        async with engine.connect() as conn:
            raw = (
                await conn.execute(text("SELECT claude_sidecar_full_models_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        return json.loads(raw)

    async def save_models(models: list[str]) -> None:
        async with sessions() as session:
            await SettingsRepository(session).update(claude_sidecar_full_models_json=json.dumps(models))

    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET claude_sidecar_full_models_json = :value WHERE id = 1"),
                {"value": '["claude-sonnet-5"]'},
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert await stored_models() == ["claude-sonnet-5", "claude-haiku-5-5"]

        async def owners() -> int:
            async with engine.connect() as conn:
                return (await conn.execute(text("SELECT COUNT(*) FROM claude_haiku_5_5_pin_ownership"))).scalar_one()

        async def replay() -> None:
            await to_thread.run_sync(lambda: command.stamp(_build_alembic_config(db_url), parent_revision))
            await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

        await save_models(["claude-sonnet-5", "claude-haiku-5-5"])
        assert await owners() == 1

        await save_models(["claude-sonnet-5"])
        await replay()
        assert await stored_models() == ["claude-sonnet-5"]

        await save_models(["claude-sonnet-5", "Claude-Haiku-5-5"])
        assert await owners() == 0
        await replay()
        assert await stored_models() == ["claude-sonnet-5", "Claude-Haiku-5-5"]

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await stored_models() == ["claude-sonnet-5", "Claude-Haiku-5-5"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_alias_pool_migration_upgrade_and_guarded_downgrade(tmp_path):
    """Upgrade keeps legacy aliases as strings (an old replica still reads them)
    and adds the pool log columns; downgrade refuses, changing nothing, while an
    alias has fallback targets, and restores the legacy shape once none does."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'alias-pools.sqlite'}"
    parent_revision = "20260923_010000_merge_gpt_6_sol_luna_and_opus_5_5_heads"
    revision = "20260923_020000_add_alias_pool_failover"
    pool_columns = {"upstream_model", "pool_attempts"}
    # A legacy alias may name another alias; it must survive the round trip.
    legacy_aliases = {"custom_r1": "cc/claude-opus-4-8", "fast": "custom_r1"}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)

    async def _aliases() -> dict[str, object]:
        async with engine.connect() as conn:
            raw = (await conn.execute(text("SELECT model_aliases_json FROM dashboard_settings"))).scalar_one()
        return json.loads(raw)

    async def _set_aliases(aliases: dict[str, object]) -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE dashboard_settings SET model_aliases_json = :v"), {"v": json.dumps(aliases)}
            )

    async def _log_columns() -> set[str]:
        async with engine.connect() as conn:
            return {row[1] for row in await conn.execute(text("PRAGMA table_info('request_logs')"))}

    async def _downgrade() -> None:
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))

    try:
        await _set_aliases(legacy_aliases)
        assert not pool_columns & await _log_columns()

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert await _aliases() == legacy_aliases
        assert pool_columns <= await _log_columns()

        pooled = {
            **legacy_aliases,
            "pooled/glm": {"targets": ["orcarouter/z-ai/glm-5.3", "z-ai/glm-5.3"]},
        }
        await _set_aliases(pooled)
        with pytest.raises(RuntimeError, match=r"alias 'pooled/glm' has fallback targets"):
            await _downgrade()
        assert await _aliases() == pooled
        assert pool_columns <= await _log_columns()

        await _set_aliases({**pooled, "pooled/glm": {"targets": ["z-ai/glm-5.3"]}})
        await _downgrade()
        assert await _aliases() == {**legacy_aliases, "pooled/glm": "z-ai/glm-5.3"}
        assert not pool_columns & await _log_columns()

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert await _aliases() == {**legacy_aliases, "pooled/glm": "z-ai/glm-5.3"}

        # A one-target object (written by a pre-release build of this change)
        # is stored as its string by the upgrade too.
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        await _set_aliases({"one": {"targets": ["x"]}, "pooled": {"targets": ["a", "b"]}, "legacy": "y"})
        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert await _aliases() == {"one": "x", "pooled": {"targets": ["a", "b"]}, "legacy": "y"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_fold_nvidia_into_openai_compat_migrates_a_configured_integration(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config
    from app.modules.openai_compat.endpoints import decrypt_endpoint_api_key, parse_openai_compat_endpoints

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'fold-nvidia.sqlite'}"
    parent_revision = "20260923_020000_add_alias_pool_failover"
    fold_revision = "20260925_000000_fold_nvidia_into_openai_compat"
    encryptor = TokenEncryptor()
    ciphertext = encryptor.encrypt("nvapi-secret")
    prefixes = '[{"prefix":"nim/","strip":true}]'

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE dashboard_settings SET nvidia_sidecar_enabled = 1, "
                    "nvidia_sidecar_api_key_encrypted = :key, "
                    "nvidia_sidecar_model_prefixes_json = :prefixes, "
                    "nvidia_sidecar_full_models_json = :models, "
                    "nvidia_sidecar_default_reasoning_effort = 'high', "
                    "nvidia_sidecar_request_timeout_seconds = 42.0, "
                    "openai_compat_endpoints_json = :existing WHERE id = 1"
                ),
                {
                    "key": ciphertext,
                    "prefixes": prefixes,
                    "models": '["z-ai/glm-5.3"]',
                    "existing": json.dumps(
                        [
                            {
                                "id": "2c9b8f3a-1e4d-4b7a-9c11-7a0e4d2b1c0a",
                                "name": "nvidia",
                                "enabled": False,
                                "base_url": "https://example.test/v1",
                            }
                        ]
                    ),
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO request_logs (request_id, requested_at, status, source, model) "
                    "VALUES ('r1', :at, 'success', 'nvidia_sidecar', 'z-ai/glm-5.3')"
                ),
                {"at": utcnow()},
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, fold_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT openai_compat_endpoints_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(dashboard_settings)"))).fetchall()}
            log_sources = [row[0] for row in (await conn.execute(text("SELECT source FROM request_logs"))).fetchall()]
        assert not any(column.startswith("nvidia_sidecar_") for column in columns)
        endpoints = parse_openai_compat_endpoints(stored)
        assert [endpoint.name for endpoint in endpoints] == ["nvidia", "NVIDIA (2)"]
        folded = endpoints[1]
        assert folded.enabled is True
        assert folded.base_url == "https://integrate.api.nvidia.com/v1"
        assert [(p.prefix, p.strip) for p in folded.prefixes] == [("nim/", True)]
        assert folded.full_models == ("z-ai/glm-5.3",)
        assert folded.default_reasoning_effort == "high"
        assert folded.request_timeout_seconds == 42.0
        assert folded.last_health_status is None
        assert decrypt_endpoint_api_key(folded, encryptor) == "nvapi-secret"
        assert log_sources == [f"openai_compat:{folded.id}"]

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(dashboard_settings)"))).fetchall()}
            stored = (
                await conn.execute(text("SELECT openai_compat_endpoints_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            enabled = (
                await conn.execute(text("SELECT nvidia_sidecar_enabled FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert "nvidia_sidecar_enabled" in columns
        assert not enabled
        assert [endpoint.name for endpoint in parse_openai_compat_endpoints(stored)] == ["nvidia", "NVIDIA (2)"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_fold_nvidia_into_openai_compat_skips_an_unconfigured_integration(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'fold-nvidia-empty.sqlite'}"
    parent_revision = "20260923_020000_add_alias_pool_failover"
    fold_revision = "20260925_000000_fold_nvidia_into_openai_compat"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=True))
    await to_thread.run_sync(lambda: run_upgrade(db_url, fold_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            stored = (
                await conn.execute(text("SELECT openai_compat_endpoints_json FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(dashboard_settings)"))).fetchall()}
        assert json.loads(stored) == []
        assert not any(column.startswith("nvidia_sidecar_") for column in columns)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lifetime_rollup_migrations_downgrades_are_non_destructive(tmp_path):
    """The daily-rollup and hourly-retention downgrades refuse to destroy
    data (Do Not Destructively Downgrade Data Without Write Provenance):
    stepping back through both revisions keeps the lifetime daily store
    (with any folded rows) and operator dashboard settings, and
    re-upgrading to head round-trips cleanly on the single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'lifetime-rollup-downgrades.sqlite'}"
    parent_revision = "20261008_020000_restore_claude_sidecar_prefix_default"
    retention_revision = "20261013_000000_add_dashboard_hourly_rollup_retention"

    await to_thread.run_sync(lambda: run_upgrade(db_url, retention_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        # Operator data written after the upgrade: one folded daily row and
        # an hourly-retention dashboard setting.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO request_usage_daily_rollups "
                    "(day_epoch, account_id, api_key_id, model, service_tier, request_kind, is_deleted) "
                    "VALUES (0, 'acc', 'key', 'm', 'flex', 'normal', 0)"
                )
            )
            await conn.execute(text("UPDATE dashboard_settings SET hourly_rollup_retention_days = 7 WHERE id = 1"))

        config = _build_alembic_config(db_url)
        # Stepping back across the settings migration keeps the column and
        # its configured value (documented no-op downgrade).
        await to_thread.run_sync(lambda: command.downgrade(config, "20261012_000000_add_daily_usage_rollups"))
        async with engine.connect() as conn:
            setting = (
                await conn.execute(text("SELECT hourly_rollup_retention_days FROM dashboard_settings WHERE id = 1"))
            ).scalar_one()
        assert setting == 7

        # Stepping back across the daily-store migration keeps the lifetime
        # table with its folded rows and the fold watermark column (also a
        # documented no-op downgrade).
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.connect() as conn:
            daily_rows = (await conn.execute(text("SELECT count(*) FROM request_usage_daily_rollups"))).scalar_one()
            state_columns = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(account_usage_rollup_state)"))).fetchall()
            }
        assert daily_rows == 1
        assert "daily_folded_through" in state_columns

        # Round-trip: the guarded upgrades tolerate the surviving objects
        # and the walk to head still succeeds.
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_prefix_write_claim_migration_repairs_a_stamped_prefixes_revision(tmp_path):
    """A database stamped with the original prefix revision, before the lock
    table was edited into that same revision, still gains the claim table
    from the successor migration."""

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'prefix-write-claims.sqlite'}"
    prefixes_revision = "20261016_000000_add_cliproxy_credential_prefixes"
    claims_revision = "20261016_010000_add_cliproxy_prefix_write_claims"

    await to_thread.run_sync(lambda: run_upgrade(db_url, prefixes_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE cliproxy_prefix_write_claims"))
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
            version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert "cliproxy_credential_prefixes" in tables
        assert "cliproxy_prefix_write_claims" not in tables
        assert version == prefixes_revision

        await to_thread.run_sync(lambda: run_upgrade(db_url, claims_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
            version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert "cliproxy_prefix_write_claims" in tables
        assert version == claims_revision

        await to_thread.run_sync(lambda: run_upgrade(db_url, claims_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert version == claims_revision
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cliproxy_routing_attribution_migration_adds_log_columns_and_sticky_pins(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cliproxy-routing.sqlite'}"
    parent_revision = "20261016_010000_add_cliproxy_prefix_write_claims"
    revision = "20261016_020000_add_cliproxy_routing_attribution"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(request_logs)"))).fetchall()}
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
        assert "sidecar_provider" not in columns
        assert "sidecar_auth_index" not in columns
        assert "cliproxy_sticky_sessions" not in tables

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert result.current_revision == revision
        async with engine.connect() as conn:
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(request_logs)"))).fetchall()}
            indexes = {row[1] for row in (await conn.execute(text("PRAGMA index_list(request_logs)"))).fetchall()}
            sticky_columns = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(cliproxy_sticky_sessions)"))).fetchall()
            }
        assert {"sidecar_provider", "sidecar_auth_index"} <= columns
        assert "idx_logs_sidecar_credential" in indexes
        assert sticky_columns == {"key", "kind", "account_id", "updated_at"}

        rerun = await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert rerun.current_revision == revision
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
        assert "cliproxy_config_snapshots" in tables
        assert "cliproxy_config_write_claims" in tables

        drop_revision = "20261017_000000_drop_cliproxy_config_editor"
        dropped = await to_thread.run_sync(lambda: run_upgrade(db_url, drop_revision, bootstrap_legacy=False))
        assert dropped.current_revision == drop_revision
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
        assert "cliproxy_config_snapshots" not in tables
        assert "cliproxy_config_write_claims" not in tables
        assert "cliproxy_credential_prefixes" in tables
        assert "cliproxy_sticky_sessions" in tables

        router_revision = "20261017_010000_drop_cliproxy_account_router"
        dropped_router = await to_thread.run_sync(lambda: run_upgrade(db_url, router_revision, bootstrap_legacy=False))
        assert dropped_router.current_revision == router_revision
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(request_logs)"))).fetchall()}
        assert "cliproxy_credential_prefixes" not in tables
        assert "cliproxy_sticky_sessions" not in tables
        assert "cliproxy_prefix_write_claims" in tables
        assert {"sidecar_provider", "sidecar_auth_index"} <= columns
        assert "sidecar_route" not in columns

        capacity_revision = "20261018_000000_add_cliproxy_capacity_router"
        restored = await to_thread.run_sync(lambda: run_upgrade(db_url, capacity_revision, bootstrap_legacy=False))
        assert restored.current_revision == capacity_revision
        async with engine.connect() as conn:
            tables = {
                row[0]
                for row in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).fetchall()
            }
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(request_logs)"))).fetchall()}
            settings_columns = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(dashboard_settings)"))).fetchall()
            }
        assert "cliproxy_sticky_sessions" in tables
        assert "sidecar_route" in columns
        assert "cliproxy_capacity_routing_enabled" in settings_columns
        assert "cache_write_input_tokens" not in columns

        cache_write_revision = "20261019_000000_add_request_log_cache_write_tokens"
        with_writes = await to_thread.run_sync(
            lambda: run_upgrade(db_url, cache_write_revision, bootstrap_legacy=False)
        )
        assert with_writes.current_revision == cache_write_revision
        async with engine.connect() as conn:
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(request_logs)"))).fetchall()}
        assert {"cache_write_input_tokens", "cached_input_tokens", "sidecar_route"} <= columns
        # The models describe the head schema, so check drift there: later
        # revisions may add columns this chain does not cover.
        head = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert head.current_revision == _HEAD_REVISION
        assert await to_thread.run_sync(lambda: check_schema_drift(db_url)) == ()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cache_write_tokens_migration_keeps_existing_rows_and_downgrade_keeps_written_values(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cache-write-tokens.sqlite'}"
    parent_revision = "20261018_000000_add_cliproxy_capacity_router"
    revision = "20261019_000000_add_request_log_cache_write_tokens"

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO request_logs (request_id, requested_at, model, status, input_tokens, "
                    "cached_input_tokens, cost_usd) VALUES ('req-before', CURRENT_TIMESTAMP, 'cc/claude-opus-5-5', "
                    "'success', 100, 60, 0.5)"
                )
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        rerun = await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert rerun.current_revision == revision
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT input_tokens, cached_input_tokens, cache_write_input_tokens, "
                        "cache_write_input_cost_usd, cost_usd FROM request_logs WHERE request_id = 'req-before'"
                    )
                )
            ).one()
        # Old rows never had their writes reported, so they stay NULL and keep
        # the cost they were recorded with.
        assert tuple(row) == (100, 60, None, None, 0.5)

        # Traffic after the upgrade records writes; the downgrade must not
        # destroy them, and a later upgrade reuses the columns as they are.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO request_logs (request_id, requested_at, model, status, input_tokens, "
                    "cached_input_tokens, cache_write_input_tokens, cache_write_input_cost_usd, cost_usd) "
                    "VALUES ('req-after', CURRENT_TIMESTAMP, 'cc/claude-opus-5-5', 'success', 100, 0, 90, 0.4, 0.45)"
                )
            )
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        reupgraded = await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert reupgraded.current_revision == revision
        async with engine.connect() as conn:
            kept = (
                await conn.execute(
                    text(
                        "SELECT cache_write_input_tokens, cache_write_input_cost_usd, cost_usd "
                        "FROM request_logs WHERE request_id = 'req-after'"
                    )
                )
            ).one()
        assert tuple(kept) == (90, 0.4, 0.45)
    finally:
        await engine.dispose()


_RESET_CREDITS_SECTION_REVISION = "20261020_000000_add_api_key_reset_credits_section"
_RESET_CREDITS_SECTION_KEYS = {
    "key-default": "upstream_limits,account_pool_usage",
    "key-empty": "",
    "key-upstream": "upstream_limits",
}


async def _seed_reset_credits_section_keys(engine) -> None:
    async with engine.begin() as conn:
        for key_id, sections in _RESET_CREDITS_SECTION_KEYS.items():
            await conn.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at, usage_sections) "
                    "VALUES (:id, :id, :hash, 'sk-clb-x', 1, CURRENT_TIMESTAMP, :sections)"
                ),
                {"id": key_id, "hash": f"hash-{key_id}", "sections": sections},
            )


async def _api_key_sections(engine) -> dict[str, str]:
    async with engine.connect() as conn:
        return {row[0]: row[1] for row in (await conn.execute(text("SELECT id, usage_sections FROM api_keys")))}


@pytest.mark.asyncio
async def test_reset_credits_section_migration_leaves_existing_keys_without_reset_credits(tmp_path, monkeypatch):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    module = importlib.import_module(f"app.db.alembic.versions.{_RESET_CREDITS_SECTION_REVISION}")
    # The shipped choice: existing keys lose reset credits like new keys.
    assert module.GRANT_RESET_CREDITS_TO_EXISTING_KEYS is False

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'reset-credits-section.sqlite'}"
    parent_revision = "20261019_000000_add_request_log_cache_write_tokens"
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        await _seed_reset_credits_section_keys(engine)
        await to_thread.run_sync(lambda: run_upgrade(db_url, _RESET_CREDITS_SECTION_REVISION, bootstrap_legacy=False))
        assert await _api_key_sections(engine) == _RESET_CREDITS_SECTION_KEYS

        # The other choice, as the flag would apply it, then the downgrade.
        # A batch smaller than the key count walks more than one keyset page.
        monkeypatch.setattr(module, "_BATCH_SIZE", 2)
        async with engine.begin() as conn:
            await conn.run_sync(module.grant_reset_credits_to_existing_keys)
            await conn.run_sync(module.grant_reset_credits_to_existing_keys)
        assert await _api_key_sections(engine) == {
            key_id: ",".join(filter(None, [sections, "reset_credits"]))
            for key_id, sections in _RESET_CREDITS_SECTION_KEYS.items()
        }

        granted = await _api_key_sections(engine)

        # The downgrade cannot tell its own grants from an admin's, so it
        # keeps every one of them.
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await _api_key_sections(engine) == granted

        # A re-upgrade keeps them too and adds nothing twice.
        await to_thread.run_sync(lambda: run_upgrade(db_url, _RESET_CREDITS_SECTION_REVISION, bootstrap_legacy=False))
        async with engine.begin() as conn:
            await conn.run_sync(module.grant_reset_credits_to_existing_keys)
        assert await _api_key_sections(engine) == granted
    finally:
        await engine.dispose()


_IS_SHARED_REVISION = "20261020_010000_add_api_key_is_shared"


async def _api_key_shared_rows(engine) -> dict[str, tuple[str, bool]]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT id, usage_sections, is_shared FROM api_keys"))
        return {row[0]: (row[1], bool(row[2])) for row in rows}


@pytest.mark.asyncio
async def test_is_shared_migration_defaults_false_and_round_trips_without_touching_sections(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'is-shared.sqlite'}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, _RESET_CREDITS_SECTION_REVISION, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        await _seed_reset_credits_section_keys(engine)
        await to_thread.run_sync(lambda: run_upgrade(db_url, _IS_SHARED_REVISION, bootstrap_legacy=False))
        # Existing keys are unshared and keep their usage sections.
        assert await _api_key_shared_rows(engine) == {
            key_id: (sections, False) for key_id, sections in _RESET_CREDITS_SECTION_KEYS.items()
        }

        async with engine.begin() as conn:
            await conn.execute(text("UPDATE api_keys SET is_shared = 1 WHERE id = 'key-default'"))
        shared = await _api_key_shared_rows(engine)
        assert shared["key-default"] == ("upstream_limits,account_pool_usage", True)

        # The downgrade drops only the flag; every key keeps its sections.
        await to_thread.run_sync(
            lambda: command.downgrade(_build_alembic_config(db_url), _RESET_CREDITS_SECTION_REVISION)
        )
        assert await _api_key_sections(engine) == _RESET_CREDITS_SECTION_KEYS

        # A re-upgrade is idempotent and starts every key unshared again.
        await to_thread.run_sync(lambda: run_upgrade(db_url, _IS_SHARED_REVISION, bootstrap_legacy=False))
        assert await _api_key_shared_rows(engine) == {
            key_id: (sections, False) for key_id, sections in _RESET_CREDITS_SECTION_KEYS.items()
        }
    finally:
        await engine.dispose()


_LIFETIME_WINDOW_REVISION = "20261021_000000_add_lifetime_api_key_limit_window"
_LIFETIME_WINDOW_PARENT = "20261020_010000_add_api_key_is_shared"


@pytest.mark.asyncio
async def test_lifetime_limit_window_migration_round_trips_on_sqlite(tmp_path):
    """SQLite stores the window as text: up and down change no schema, and a lifetime row survives."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'lifetime-limit-window.sqlite'}"
    await to_thread.run_sync(lambda: run_upgrade(db_url, _LIFETIME_WINDOW_PARENT, bootstrap_legacy=True))
    engine = create_async_engine(db_url, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await to_thread.run_sync(lambda: run_upgrade(db_url, _LIFETIME_WINDOW_REVISION, bootstrap_legacy=False))
        async with session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active, created_at)"
                    " VALUES ('key_life', 'key_life', 'hash_life', 'sk-life', 1, '2026-10-21 00:00:00')"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO api_key_limits (api_key_id, limit_type, limit_window, max_value,"
                    " current_value, reset_at) VALUES ('key_life', 'cost_usd', 'lifetime', 5000000, 0,"
                    " '9999-12-31 00:00:00')"
                )
            )
            await session.commit()

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), _LIFETIME_WINDOW_PARENT))
        await to_thread.run_sync(lambda: run_upgrade(db_url, _LIFETIME_WINDOW_REVISION, bootstrap_legacy=False))
        async with session_factory() as session:
            window = (
                await session.execute(text("SELECT limit_window FROM api_key_limits WHERE api_key_id = 'key_life'"))
            ).scalar_one()
        assert window == "lifetime"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only enum migration test",
)
async def test_postgresql_lifetime_limit_window_migration_adds_the_enum_value(db_setup):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async def _enum_values() -> list[str]:
        async with SessionLocal() as session:
            rows = await session.execute(text("SELECT unnest(enum_range(NULL::limit_window))::text"))
            return [str(row[0]) for row in rows]

    assert "lifetime" in await _enum_values()
    # The downgrade cannot drop an enum value in place, and a rerun is a no-op.
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), _LIFETIME_WINDOW_PARENT))
    await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=False))
    assert (await _enum_values()).count("lifetime") == 1


async def test_http_bridge_event_chunks_migration_preserves_legacy_and_guards_downgrade(tmp_path):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'http-bridge-event-chunks.sqlite'}"
    parent_revision = "20260821_000000_add_retry_circuit_admission_generation"
    chunk_revision = "20260826_000000_add_http_bridge_event_chunks"

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        return {
            "has_chunks": inspector.has_table("http_bridge_operation_event_chunks"),
            "operation_columns": {column["name"] for column in inspector.get_columns("http_bridge_operations")},
        }

    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_sessions (
                        id, session_key_kind, session_key_value, session_key_hash,
                        api_key_scope, owner_epoch, state, created_at, updated_at, last_seen_at
                    ) VALUES (
                        'session-legacy', 'session_header', 'legacy', 'legacy-hash',
                        '__anonymous__', 0, 'closed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operations (
                        operation_id, session_id, request_fingerprint, request_text,
                        state, response_id, recovery_dispatch_count, event_bytes,
                        event_spool_complete, created_at, updated_at
                    ) VALUES (
                        'operation-legacy', 'session-legacy', 'fingerprint-legacy', '{}',
                        'completed', 'response-legacy', 0, 8, true, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operation_events (
                        event_id, operation_id, sequence_number, event_fingerprint, event_text, created_at
                    ) VALUES (
                        'event-legacy', 'operation-legacy', 1, 'event-fingerprint',
                        'legacy-event', CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, chunk_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
            assert state["has_chunks"] is True
            assert "spool_format" in state["operation_columns"]
            assert (
                await conn.execute(
                    text("SELECT spool_format FROM http_bridge_operations WHERE operation_id = 'operation-legacy'")
                )
            ).scalar_one() == "rows_v1"
            assert (
                await conn.execute(
                    text("SELECT event_text FROM http_bridge_operation_events WHERE event_id = 'event-legacy'")
                )
            ).scalar_one() == "legacy-event"

        config = _build_alembic_config(db_url)
        event.listen(Engine, "connect", _enable_sqlite_foreign_keys)
        try:
            await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        finally:
            event.remove(Engine, "connect", _enable_sqlite_foreign_keys)
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
            assert state["has_chunks"] is False
            assert "spool_format" not in state["operation_columns"]
            assert (
                await conn.execute(
                    text("SELECT event_text FROM http_bridge_operation_events WHERE event_id = 'event-legacy'")
                )
            ).scalar_one() == "legacy-event"

        await to_thread.run_sync(lambda: run_upgrade(db_url, chunk_revision, bootstrap_legacy=False))
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE http_bridge_operations SET spool_format = 'chunks_v2' "
                    "WHERE operation_id = 'operation-legacy'"
                )
            )

        with pytest.raises(RuntimeError, match="cannot downgrade while chunks_v2 operations exist"):
            await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE http_bridge_operations SET spool_format = 'rows_v1' WHERE operation_id = 'operation-legacy'"
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operation_event_chunks (
                        operation_id, first_sequence_number, event_count, codec,
                        uncompressed_bytes, payload, payload_sha256, created_at
                    ) VALUES (
                        'operation-legacy', 1, 1, 'test-codec', 1, X'00', 'chunk-hash', CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        with pytest.raises(RuntimeError, match="cannot downgrade while durable transcript chunks exist"):
            await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.connect() as conn:
            state = await conn.run_sync(_schema_state)
            assert state["has_chunks"] is True
            assert "spool_format" in state["operation_columns"]
            assert (
                await conn.execute(text("SELECT COUNT(*) FROM http_bridge_operation_event_chunks"))
            ).scalar_one() == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subscription_overflow_settings_columns_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the two nullable overflow designation columns without touching
    the seeded row; downgrade drops them; a partially applied schema (one column
    pre-created) upgrades idempotently; a final walk to head proves the revision
    sits on a single-head graph."""
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'subscription-overflow-settings.sqlite'}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"
    overflow_revision = "20260908_000000_add_subscription_overflow"
    column_names = {"subscription_overflow_source_id", "subscription_overflow_drain_until"}

    def _overflow_columns(sync_conn) -> dict[str, dict[str, object]]:
        return {
            column["name"]: {"nullable": column["nullable"], "type": str(column["type"]).upper()}
            for column in sa_inspect(sync_conn).get_columns("dashboard_settings")
            if column["name"] in column_names
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(_overflow_columns) == {}

        await to_thread.run_sync(lambda: run_upgrade(db_url, overflow_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            columns = await conn.run_sync(_overflow_columns)
            rows = (
                await conn.execute(
                    text(
                        "SELECT subscription_overflow_source_id, subscription_overflow_drain_until "
                        "FROM dashboard_settings"
                    )
                )
            ).all()
        assert columns == {
            "subscription_overflow_source_id": {"nullable": True, "type": "VARCHAR"},
            "subscription_overflow_drain_until": {"nullable": True, "type": "DATETIME"},
        }
        # The seeded settings row keeps NULLs: overflow stays off and no drain
        # deadline is armed on existing installs (no backfill, no server default).
        assert rows
        assert all(row == (None, None) for row in rows)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.connect() as conn:
            assert await conn.run_sync(_overflow_columns) == {}

        # Idempotent re-run: a column pre-created by an interrupted earlier
        # attempt is kept and only the missing one is added.
        async with engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE dashboard_settings ADD COLUMN subscription_overflow_source_id VARCHAR")
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, overflow_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            assert set(await conn.run_sync(_overflow_columns)) == column_names

        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        async with engine.connect() as conn:
            # The feature was withdrawn: walking on to head runs
            # 20260914_000000_drop_subscription_overflow_schema, which takes both
            # columns away again. This revision still has to add them on the way
            # through, because an old install upgrades through it.
            assert await conn.run_sync(_overflow_columns) == {}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_model_source_pins_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade creates ``model_source_pins`` with its primary key, no foreign key,
    and the purge-at index; downgrade removes it; a table pre-created without
    its index (interrupted earlier attempt) receives the index on re-run."""
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'model-source-pins.sqlite'}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"
    overflow_revision = "20260908_000000_add_subscription_overflow"

    def _schema_state(sync_conn):
        inspector = sa_inspect(sync_conn)
        if not inspector.has_table("model_source_pins"):
            return None
        columns = inspector.get_columns("model_source_pins")
        return {
            "nullable": {column["name"]: column["nullable"] for column in columns},
            "types": {column["name"]: str(column["type"]).upper() for column in columns},
            "primary_key": inspector.get_pk_constraint("model_source_pins")["constrained_columns"],
            "foreign_keys": inspector.get_foreign_keys("model_source_pins"),
            "indexes": {
                index["name"]: tuple(index["column_names"]) for index in inspector.get_indexes("model_source_pins")
            },
        }

    expected_state = {
        "nullable": {
            "pin_key": False,
            "kind": False,
            "source_id": False,
            "api_key_id": True,
            "created_at": False,
            "last_seen_at": False,
            "expires_at": False,
            "purge_at": False,
        },
        "types": {
            "pin_key": "VARCHAR",
            "kind": "VARCHAR",
            "source_id": "VARCHAR",
            "api_key_id": "VARCHAR",
            "created_at": "DATETIME",
            "last_seen_at": "DATETIME",
            "expires_at": "DATETIME",
            "purge_at": "DATETIME",
        },
        "primary_key": ["pin_key"],
        # source_id deliberately carries no foreign key: pins outlive a deleted
        # source for the drain window instead of cascading away.
        "foreign_keys": [],
        "indexes": {"ix_model_source_pins_purge_at": ("purge_at",)},
    }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is None

        await to_thread.run_sync(lambda: run_upgrade(db_url, overflow_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) == expected_state
            assert (await conn.execute(text("SELECT COUNT(*) FROM model_source_pins"))).scalar_one() == 0

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is None

        # Idempotent re-run: the table guard skips CREATE TABLE for a
        # pre-existing table, and the independently guarded index step must
        # still add the missing purge-at index.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE model_source_pins (
                        pin_key VARCHAR NOT NULL PRIMARY KEY,
                        kind VARCHAR NOT NULL,
                        source_id VARCHAR NOT NULL,
                        api_key_id VARCHAR,
                        created_at DATETIME NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        expires_at DATETIME NOT NULL,
                        purge_at DATETIME NOT NULL
                    )
                    """
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, overflow_revision, bootstrap_legacy=False))
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) == expected_state

        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        async with engine.connect() as conn:
            assert await conn.run_sync(_schema_state) is None

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        async with engine.connect() as conn:
            # The feature was withdrawn: walking on to head runs
            # 20260914_000000_drop_subscription_overflow_schema, which drops the
            # table and its indexes. This revision still has to build it on the
            # way through, because an old install upgrades through it.
            assert await conn.run_sync(_schema_state) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decoy_index_ddl",
    [
        pytest.param("CREATE INDEX ix_model_source_pins_purge_at ON model_source_pins (kind)", id="kind-column"),
        pytest.param(
            "CREATE UNIQUE INDEX ix_model_source_pins_purge_at ON model_source_pins (purge_at)", id="unique-purge-at"
        ),
    ],
)
async def test_model_source_pins_index_migration_replaces_valid_decoy_index(tmp_path, decoy_index_ddl):
    """A pre-existing, valid index that merely shares the purge-at index name is rebuilt.

    The table guard skips ``CREATE TABLE`` for a pre-existing table, so the
    index step must inspect the reflected definition instead of accepting the
    name: a same-named index on ``kind`` (or a unique one on ``purge_at``) would
    otherwise leave the revision marked applied without the index this
    revision promises.
    """
    from sqlalchemy import inspect as sa_inspect

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'model-source-pins-decoy.sqlite'}"
    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"
    overflow_revision = "20260908_000000_add_subscription_overflow"

    def _indexes(sync_conn) -> dict[str, tuple[tuple[str, ...], bool]]:
        return {
            index["name"]: (tuple(index["column_names"]), bool(index["unique"]))
            for index in sa_inspect(sync_conn).get_indexes("model_source_pins")
        }

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE model_source_pins (
                        pin_key VARCHAR NOT NULL PRIMARY KEY,
                        kind VARCHAR NOT NULL,
                        source_id VARCHAR NOT NULL,
                        api_key_id VARCHAR,
                        created_at DATETIME NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        expires_at DATETIME NOT NULL,
                        purge_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await conn.execute(text(decoy_index_ddl))
        async with engine.connect() as conn:
            assert await conn.run_sync(_indexes) != {"ix_model_source_pins_purge_at": (("purge_at",), False)}

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, overflow_revision, bootstrap_legacy=False))
        assert result.current_revision == overflow_revision
        async with engine.connect() as conn:
            assert await conn.run_sync(_indexes) == {"ix_model_source_pins_purge_at": (("purge_at",), False)}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_drop_overflow_downgrade_repairs_pin_indexes_on_pre_existing_table(tmp_path):
    """Downgrading the withdrawal onto a database that already carries the table builds both indexes.

    The table guard skips ``CREATE TABLE`` for a pre-existing
    ``model_source_pins`` -- an earlier downgrade interrupted between the table
    and its indexes, or a partial restore that carries the table alone. Riding
    the two ``CREATE INDEX`` calls along with the table would leave such a
    database stamped at the parent with neither index and nothing later to
    build them, so each index is reflected on its own.
    """
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'drop-overflow-downgrade.sqlite'}"
    drop_revision = "20260914_000000_drop_subscription_overflow_schema"
    parent_revision = "20260913_000000_add_oidc_provider_flow"

    def _indexes(sync_conn) -> dict[str, tuple[tuple[str, ...], bool]]:
        inspector = sa_inspect(sync_conn)
        if not inspector.has_table("model_source_pins"):
            return {}
        return {
            str(index["name"]): (tuple(index["column_names"]), bool(index["unique"]))
            for index in inspector.get_indexes("model_source_pins")
        }

    def _settings_columns(sync_conn) -> set[str]:
        return {
            str(column["name"])
            for column in sa_inspect(sync_conn).get_columns("dashboard_settings")
            if str(column["name"]).startswith("subscription_overflow_")
        }

    result = await to_thread.run_sync(lambda: run_upgrade(db_url, drop_revision, bootstrap_legacy=False))
    assert result.current_revision == drop_revision
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(_indexes) == {}
            assert await conn.run_sync(_settings_columns) == set()

        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE model_source_pins (
                        pin_key VARCHAR NOT NULL PRIMARY KEY,
                        kind VARCHAR NOT NULL,
                        source_id VARCHAR NOT NULL,
                        api_key_id VARCHAR,
                        created_at DATETIME NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        expires_at DATETIME NOT NULL,
                        purge_at DATETIME NOT NULL
                    )
                    """
                )
            )

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            # Both indexes present, and the settings columns are back: the
            # restored schema matches the revision this downgrades to, whatever
            # state the table was found in.
            assert await conn.run_sync(_indexes) == {
                "ix_model_source_pins_purge_at": (("purge_at",), False),
                "ix_model_source_pins_kind_expires_at": (("kind", "expires_at"), False),
            }
            assert await conn.run_sync(_settings_columns) == {
                "subscription_overflow_source_id",
                "subscription_overflow_drain_until",
            }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only invalid pin-index repair test",
)
@pytest.mark.parametrize("mark_invalid", [pytest.param(True, id="invalid"), pytest.param(False, id="valid-decoy")])
async def test_model_source_pins_index_migration_repairs_invalid_leftover_postgresql(db_setup, mark_invalid):
    """A pre-existing ``model_source_pins`` table whose purge-at index is wrong is repaired.

    The table guard skips ``CREATE TABLE`` when the table already exists, so the
    index step must not accept a same-named index by name: neither one left
    invalid by an interrupted out-of-band ``CREATE INDEX CONCURRENTLY`` nor a
    valid one on the wrong column. Step the schema back below the overflow
    revision, plant a decoy key-only index (optionally marked invalid), and
    assert the re-applied migration replaces it with a valid index on
    ``purge_at``.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config

    parent_revision = "20260830_000000_add_quota_warmup_claim_expiry"
    index_name = "ix_model_source_pins_purge_at"

    await run_startup_migrations(_DATABASE_URL)
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent_revision))

    async with SessionLocal() as session:
        await session.execute(
            text(
                """
                CREATE TABLE model_source_pins (
                    pin_key VARCHAR NOT NULL PRIMARY KEY,
                    kind VARCHAR NOT NULL,
                    source_id VARCHAR NOT NULL,
                    api_key_id VARCHAR,
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    purge_at TIMESTAMP WITH TIME ZONE NOT NULL
                )
                """
            )
        )
        await session.execute(text(f"CREATE INDEX {index_name} ON model_source_pins (kind)"))
        if mark_invalid:
            await session.execute(
                text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"),
                {"name": index_name},
            )
        await session.commit()

    # Stop at the revision under test rather than at head: the feature was
    # withdrawn and 20260914_000000_drop_subscription_overflow_schema takes the
    # table (and with it this index) away again. The repair still has to happen
    # on the way through, because an install stranded below it upgrades here.
    overflow_revision = "20260908_000000_add_subscription_overflow"
    await to_thread.run_sync(lambda: command.upgrade(_build_alembic_config(_DATABASE_URL), overflow_revision))

    async with SessionLocal() as session:
        indisvalid = (
            await session.execute(
                text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": index_name},
            )
        ).scalar_one()
        indexdef = (
            await session.execute(
                text("SELECT pg_get_indexdef(CAST(:name AS regclass))"),
                {"name": index_name},
            )
        ).scalar_one()

    assert indisvalid is True
    assert indexdef.endswith("(purge_at)")  # rebuilt on purge_at, not the accepted decoy on kind
    assert indexdef.startswith("CREATE INDEX ")  # non-unique, as the ORM declares it

    # Leave the database at head for the rest of the suite, and record that the
    # withdrawal removes the repaired index along with its table.
    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION
    async with SessionLocal() as session:
        assert (
            await session.execute(
                text("SELECT 1 FROM pg_class WHERE relname = :name"),
                {"name": index_name},
            )
        ).scalar() is None


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only invalid kind/expires-at pin-index repair test",
)
async def test_model_source_pins_kind_expires_index_repairs_invalid_leftover_postgresql(db_setup):
    """An interrupted ``CREATE INDEX CONCURRENTLY`` leaves an invalid index; the revision rebuilds it.

    ``CREATE INDEX CONCURRENTLY IF NOT EXISTS`` would happily accept the
    leftover by name, and an invalid index serves no query while still blocking
    the create -- so the revision drops it first when ``pg_index.indisvalid`` is
    false. Step back below the revision, plant an invalid same-named index, and
    assert the re-applied migration leaves a valid one on ``(kind, expires_at)``.
    """
    from alembic import command

    from app.db.migrate import _build_alembic_config

    parent_revision = "20260910_020000_add_dashboard_role_mappings"
    index_name = "ix_model_source_pins_kind_expires_at"

    await run_startup_migrations(_DATABASE_URL)
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent_revision))

    async with SessionLocal() as session:
        assert (
            await session.execute(
                text("SELECT 1 FROM pg_class WHERE relname = :name"),
                {"name": index_name},
            )
        ).scalar() is None
        await session.execute(text(f"CREATE INDEX {index_name} ON model_source_pins (kind)"))
        await session.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"),
            {"name": index_name},
        )
        await session.commit()

    # Stop at the revision under test rather than at head: the feature was
    # withdrawn and 20260914_000000_drop_subscription_overflow_schema takes the
    # table (and with it this index) away again. The repair still has to happen
    # on the way through, because an install stranded below it upgrades here.
    index_revision = "20260911_000000_model_source_pins_kind_expires_index"
    await to_thread.run_sync(lambda: command.upgrade(_build_alembic_config(_DATABASE_URL), index_revision))

    async with SessionLocal() as session:
        indisvalid = (
            await session.execute(
                text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": index_name},
            )
        ).scalar_one()
        indexdef = (
            await session.execute(
                text("SELECT pg_get_indexdef(CAST(:name AS regclass))"),
                {"name": index_name},
            )
        ).scalar_one()

    assert indisvalid is True
    assert indexdef.endswith("(kind, expires_at)")  # rebuilt, not the accepted invalid decoy on kind alone
    assert indexdef.startswith("CREATE INDEX ")

    # Leave the database at head for the rest of the suite, and record that the
    # withdrawal removes the repaired index along with its table.
    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION
    async with SessionLocal() as session:
        assert (
            await session.execute(
                text("SELECT 1 FROM pg_class WHERE relname = :name"),
                {"name": index_name},
            )
        ).scalar() is None


@pytest.mark.asyncio
async def test_retired_prewarm_canary_columns_stay_insertable_for_legacy_replicas(tmp_path):
    from sqlalchemy import inspect as sa_inspect

    from app.db.models import RequestLog

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'retired-prewarm-canary-columns.sqlite'}"
    retired_columns = {"prewarm_canary_bucket", "prewarm_eligible_reason"}

    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))

    # The ORM no longer maps the retired columns...
    assert not (retired_columns & set(RequestLog.__table__.columns.keys()))

    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            head_columns = await conn.run_sync(
                lambda sync_conn: {column["name"] for column in sa_inspect(sync_conn).get_columns("request_logs")}
            )
            # ...but the head schema still carries them, so a replica running the
            # previous release (which maps them and renders explicit NULLs in its
            # INSERT) keeps writing request logs while the migration Job has
            # already run ahead of the workload roll.
            assert retired_columns <= head_columns
            await conn.execute(
                text(
                    """
                    INSERT INTO request_logs (
                        id, account_id, request_id, requested_at, model, input_tokens, output_tokens,
                        cached_input_tokens, reasoning_tokens, reasoning_effort, latency_ms, status,
                        error_code, error_message, prewarm_status, prewarm_canary_bucket, prewarm_eligible_reason
                    )
                    VALUES (
                        1, 'acc_prewarm_legacy', 'req_prewarm_legacy', '2026-07-01 00:00:00', 'gpt-5', 10, 20,
                        0, 0, NULL, 100, 'ok', NULL, NULL, 'success', NULL, NULL
                    )
                    """
                )
            )
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT account_id, model, status, prewarm_status FROM request_logs WHERE id = 1")
                )
            ).one()
        assert tuple(row) == ("acc_prewarm_legacy", "gpt-5", "ok", "success")
    finally:
        await engine.dispose()

    # The retained physical columns are an allow-listed drift, not a schema defect.
    assert await to_thread.run_sync(lambda: check_schema_drift(db_url)) == ()


@pytest.mark.asyncio
async def test_dashboard_stream_bridge_budget_migration_upgrade_and_downgrade(tmp_path):
    """M1: upgrade adds the two nullable ``dashboard_settings`` budget columns,
    downgrade drops them, and a final walk to head proves a single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-stream-bridge-budgets.sqlite'}"
    parent_revision = "20260909_100000_dashboard_codex_prewarm"
    budgets_revision = "20260909_080000_dashboard_stream_bridge_budgets"
    columns = {
        "http_responses_stream_request_budget_seconds",
        "http_responses_session_bridge_request_budget_seconds",
    }

    async def _dashboard_settings_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            return {row[1] for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert not columns & await _dashboard_settings_columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, budgets_revision, bootstrap_legacy=False))
        assert columns <= await _dashboard_settings_columns(engine)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert not columns & await _dashboard_settings_columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert columns <= await _dashboard_settings_columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_automation_run_claim_budget_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the nullable ``automation_runs.claim_budget_seconds`` column,
    downgrade drops it, and a final walk to head proves the revision sits on a
    single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'automation-run-claim-budget.sqlite'}"
    parent_revision = "20260909_060000_add_report_rollup"
    claim_budget_revision = "20260909_070000_automation_run_claim_budget"

    async def _automation_run_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('automation_runs')"))
            return {row[1] for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert "claim_budget_seconds" not in await _automation_run_columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, claim_budget_revision, bootstrap_legacy=False))
        assert "claim_budget_seconds" in await _automation_run_columns(engine)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert "claim_budget_seconds" not in await _automation_run_columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert "claim_budget_seconds" in await _automation_run_columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dashboard_codex_prewarm_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the nullable ``dashboard_settings.http_responses_session_bridge_codex_prewarm_enabled``
    column (M3 codex prewarm), downgrade drops it, and a final walk to head proves
    the revision sits on a single-head graph. The parent is read from the script
    so re-chaining the revision at merge time does not break the test."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-codex-prewarm.sqlite'}"
    prewarm_revision = "20260909_100000_dashboard_codex_prewarm"
    column = "http_responses_session_bridge_codex_prewarm_enabled"
    config = _build_alembic_config(db_url)
    parent_revision = ScriptDirectory.from_config(config).get_revision(prewarm_revision).down_revision
    assert isinstance(parent_revision, str)

    async def _dashboard_settings_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            return {row[1] for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert column not in await _dashboard_settings_columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, prewarm_revision, bootstrap_legacy=False))
        assert column in await _dashboard_settings_columns(engine)

        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert column not in await _dashboard_settings_columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert column in await _dashboard_settings_columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dashboard_background_job_toggles_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the three nullable background-job toggle columns to
    ``dashboard_settings`` (M2 background jobs), downgrade drops them, and a
    final walk to head proves the revision sits on a single-head graph. The
    parent is read from the script directory so a re-chain at merge time does
    not need a test edit."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dashboard-background-job-toggles.sqlite'}"
    toggles_revision = "20260909_090000_dashboard_background_job_toggles"
    toggle_columns = {
        "auth_guardian_enabled",
        "automations_scheduler_enabled",
        "rate_limit_reset_credits_refresh_enabled",
    }
    config = _build_alembic_config(db_url)
    parent_revision = ScriptDirectory.from_config(config).get_revision(toggles_revision).down_revision
    assert isinstance(parent_revision, str)

    async def _settings_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            return {row[1] for row in rows}

    async def _toggle_column_shape(engine) -> dict[str, tuple[int, object]]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            # (notnull, dflt_value) per PRAGMA table_info.
            return {row[1]: (row[3], row[4]) for row in rows if row[1] in toggle_columns}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert not (toggle_columns & await _settings_columns(engine))

        await to_thread.run_sync(lambda: run_upgrade(db_url, toggles_revision, bootstrap_legacy=False))
        assert toggle_columns <= await _settings_columns(engine)

        # "Inherit" is the migrated state: the columns must be nullable with no
        # server default, so an existing row keeps reading the environment alias
        # instead of being seeded from it.
        assert await _toggle_column_shape(engine) == {name: (0, None) for name in toggle_columns}

        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert not (toggle_columns & await _settings_columns(engine))

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert toggle_columns <= await _settings_columns(engine)
    finally:
        await engine.dispose()


# M5 conversation archive
@pytest.mark.asyncio
async def test_dashboard_conversation_archive_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the nullable ``conversation_archive_enabled`` column; downgrade drops it;
    a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'conversation-archive.sqlite'}"
    archive_revision = "20260909_120000_dashboard_conversation_archive"
    # Read the parent from the graph, not from a literal: this revision is the
    # tail of a stack whose merge order re-chains ``down_revision``.
    parent_revision = (
        ScriptDirectory.from_config(_build_alembic_config(db_url)).get_revision(archive_revision).down_revision
    )
    assert isinstance(parent_revision, str)

    async def _columns(engine) -> dict[str, dict[str, object]]:
        async with engine.connect() as conn:
            result = await conn.execute(text("PRAGMA table_info(dashboard_settings)"))
            return {row[1]: {"notnull": row[3], "default": row[4]} for row in result.fetchall()}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert "conversation_archive_enabled" not in await _columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, archive_revision, bootstrap_legacy=False))
        columns = await _columns(engine)
        # Nullable without a default: NULL = inherit the env alias / code default.
        assert columns["conversation_archive_enabled"] == {"notnull": 0, "default": None}

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert "conversation_archive_enabled" not in await _columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert "conversation_archive_enabled" in await _columns(engine)
    finally:
        await engine.dispose()


# end M5 conversation archive


# R2 spool retention
@pytest.mark.asyncio
async def test_dashboard_spool_retention_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the nullable ``http_responses_session_bridge_operation_spool_retention_seconds``
    column; downgrade drops it; a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'spool-retention.sqlite'}"
    spool_revision = "20260910_010000_dashboard_spool_retention"
    column = "http_responses_session_bridge_operation_spool_retention_seconds"
    # Read the parent from the graph, not from a literal: a rebase onto a
    # newer main re-chains ``down_revision``.
    parent_revision = (
        ScriptDirectory.from_config(_build_alembic_config(db_url)).get_revision(spool_revision).down_revision
    )
    assert isinstance(parent_revision, str)

    async def _columns(engine) -> dict[str, dict[str, object]]:
        async with engine.connect() as conn:
            result = await conn.execute(text("PRAGMA table_info(dashboard_settings)"))
            return {row[1]: {"notnull": row[3], "default": row[4]} for row in result.fetchall()}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert column not in await _columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, spool_revision, bootstrap_legacy=False))
        columns = await _columns(engine)
        # Nullable without a default: NULL = inherit the env alias / 7-day default.
        assert columns[column] == {"notnull": 0, "default": None}

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert column not in await _columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert column in await _columns(engine)
    finally:
        await engine.dispose()


# end R2 spool retention


_LIVE_FACET_INDEXES = {
    "idx_logs_live_api_key",
    "idx_logs_live_model_effort",
    "idx_logs_live_status_error",
}
_LIVE_FACET_PARENT_REVISION = "20260909_120000_dashboard_conversation_archive"
_LIVE_FACET_REVISION = "20260909_130000_add_request_logs_live_facet_indexes"


@pytest.mark.asyncio
async def test_request_logs_live_facet_indexes_migration_upgrade_and_downgrade(tmp_path):
    """The three live-row partial facet indexes round-trip and tolerate re-application."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'request-logs-live-facet.sqlite'}"

    async def _request_log_indexes(engine) -> dict[str, bool]:
        async with engine.connect() as conn:
            rows = (await conn.execute(text("PRAGMA index_list('request_logs')"))).fetchall()
            # PRAGMA index_list columns: seq, name, unique, origin, partial.
            return {str(row[1]): bool(row[4]) for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, _LIVE_FACET_PARENT_REVISION, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        indexes = await _request_log_indexes(engine)
        assert not (_LIVE_FACET_INDEXES & indexes.keys())

        await to_thread.run_sync(lambda: run_upgrade(db_url, _LIVE_FACET_REVISION, bootstrap_legacy=False))
        indexes = await _request_log_indexes(engine)
        assert _LIVE_FACET_INDEXES <= indexes.keys()
        # Partial: the predicate excludes soft-deleted rows.
        assert all(indexes[name] for name in _LIVE_FACET_INDEXES)

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), _LIVE_FACET_PARENT_REVISION))
        indexes = await _request_log_indexes(engine)
        assert not (_LIVE_FACET_INDEXES & indexes.keys())

        # Re-upgrade against an operator-precreated index (the out-of-band
        # mitigation shares the migration's names) so IF NOT EXISTS is
        # exercised on an existing index, not only the fresh-create branch.
        async with engine.begin() as conn:
            await conn.execute(
                text("CREATE INDEX idx_logs_live_api_key ON request_logs (api_key_id) WHERE deleted_at IS NULL")
            )
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        indexes = await _request_log_indexes(engine)
        assert _LIVE_FACET_INDEXES <= indexes.keys()
        assert all(indexes[name] for name in _LIVE_FACET_INDEXES)
    finally:
        await engine.dispose()

    assert await to_thread.run_sync(lambda: check_schema_drift(db_url)) == ()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only invalid live facet index repair test",
)
async def test_request_logs_live_facet_index_migration_repairs_invalid_leftover_postgresql(db_setup):
    """An invalid leftover from an interrupted CREATE INDEX CONCURRENTLY is
    rebuilt as a partial index, while a valid operator-precreated index (the
    out-of-band mitigation shares the migration's names) is kept by IF NOT
    EXISTS."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    index_name = "idx_logs_live_model_effort"
    precreated_index_name = "idx_logs_live_api_key"

    await run_startup_migrations(_DATABASE_URL)
    await to_thread.run_sync(
        lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), _LIVE_FACET_PARENT_REVISION)
    )

    async with SessionLocal() as session:
        await session.execute(
            text(f"CREATE INDEX {precreated_index_name} ON request_logs (api_key_id) WHERE deleted_at IS NULL")
        )
        await session.execute(text(f"CREATE INDEX {index_name} ON request_logs (model)"))
        await session.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"),
            {"name": index_name},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        validity = {
            str(row[0]): bool(row[1])
            for row in (
                await session.execute(
                    text(
                        "SELECT c.relname, i.indisvalid FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname LIKE 'idx_logs_live_%'"
                    )
                )
            ).fetchall()
        }
        indexdefs = {
            str(row[0]): str(row[1])
            for row in (
                await session.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE tablename = 'request_logs' AND indexname LIKE 'idx_logs_live_%'"
                    )
                )
            ).fetchall()
        }

    assert validity == dict.fromkeys(_LIVE_FACET_INDEXES, True)
    assert set(indexdefs) == _LIVE_FACET_INDEXES
    assert "(model, reasoning_effort)" in indexdefs[index_name]  # rebuilt, not the accepted decoy
    assert "(api_key_id)" in indexdefs[precreated_index_name]  # kept by IF NOT EXISTS
    assert all("WHERE (deleted_at IS NULL)" in indexdef for indexdef in indexdefs.values())


async def test_missing_cost_index_upgrade_downgrade_and_query_plan(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'missing-cost.sqlite'}"
    parent = "20260909_130000_add_request_logs_live_facet_indexes"
    await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            plan = (
                await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM request_logs WHERE id > 0 AND cost_usd IS NULL "
                        "AND model_source_id IS NULL AND input_tokens IS NOT NULL "
                        "AND (output_tokens IS NOT NULL OR reasoning_tokens IS NOT NULL) "
                        "AND (model_source_kind IS NULL OR model_source_kind = :kind) ORDER BY id LIMIT 200"
                    ),
                    {"kind": "subscription"},
                )
            ).fetchall()
            assert "idx_logs_missing_cost" in str(plan)
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent))
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM sqlite_master WHERE name='idx_logs_missing_cost'")) == 0
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert await to_thread.run_sync(lambda: check_schema_drift(db_url)) == ()
    finally:
        await engine.dispose()


async def _omit_context_tables_from_historical_schema() -> None:
    """Current metadata must not pre-create tables when simulating older revisions."""
    async with SessionLocal() as session:
        await session.execute(text("DROP TABLE IF EXISTS codex_context_participants"))
        await session.execute(text("DROP TABLE IF EXISTS codex_context_sessions"))
        await session.commit()


@pytest.fixture
async def db_setup(_reset_db_state):
    await _omit_context_tables_from_historical_schema()
    return _reset_db_state


@pytest.mark.asyncio
async def test_codex_context_migration_preserves_rows_and_round_trips(db_setup):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    parent = "20260830_000000_add_quota_warmup_claim_expiry"
    tables = {"codex_context_sessions", "codex_context_participants"}
    await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(_make_account("context-preserved", "test@example.com", "plus"))
        await session.execute(
            text("INSERT INTO codex_context_sessions VALUES ('00000000-0000-4000-8000-000000000011', 'key', 'owner')")
        )
        await session.execute(
            text("INSERT INTO codex_context_participants VALUES ('00000000-0000-4000-8000-000000000011', 'owner')")
        )
        await session.commit()
    await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
    async with SessionLocal() as session:
        assert await session.scalar(text("SELECT count(*) FROM codex_context_participants")) == 1
        assert await session.scalar(text("SELECT owner_account_id FROM codex_context_sessions")) == "owner"
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent))
    engine = create_async_engine(_DATABASE_URL)
    try:
        async with engine.connect() as conn:
            assert not tables & set(await conn.run_sync(lambda c: sa_inspect(c).get_table_names()))
        await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
        async with engine.connect() as conn:
            assert tables <= set(await conn.run_sync(lambda c: sa_inspect(c).get_table_names()))
        assert not check_schema_drift(_DATABASE_URL)
        async with SessionLocal() as session:
            assert await session.get(Account, "context-preserved") is not None
            assert await session.scalar(text("SELECT count(*) FROM codex_context_sessions")) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_astra_notes_key_migration_defaults_and_round_trip(db_setup):
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    parent = "20260922_000000_merge_context_scim_overflow_heads"
    config = _build_alembic_config(_DATABASE_URL)
    await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
    await to_thread.run_sync(lambda: command.downgrade(config, parent))
    engine = create_async_engine(_DATABASE_URL)
    try:
        async with engine.begin() as conn:
            assert "auto_enable_astra_notes" not in await conn.run_sync(
                lambda c: {column["name"] for column in sa_inspect(c).get_columns("api_keys")}
            )
            await conn.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active) "
                    "VALUES ('notes-migration', 'Existing key', 'synthetic-hash', 'test', TRUE)"
                )
            )
        for _ in range(2):
            await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
            async with engine.begin() as conn:
                row = (
                    await conn.execute(
                        text("SELECT name, auto_enable_astra_notes FROM api_keys WHERE id = 'notes-migration'")
                    )
                ).one()
                assert row[0] == "Existing key"
                assert not row[1]
                await conn.execute(text("UPDATE api_keys SET auto_enable_astra_notes = TRUE"))
            assert not await to_thread.run_sync(lambda: check_schema_drift(_DATABASE_URL))
            await to_thread.run_sync(lambda: command.downgrade(config, parent))
        await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, "head", bootstrap_legacy=True))
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "existing_tables",
    [
        ("codex_context_sessions",),
        ("codex_context_participants",),
        ("codex_context_sessions", "codex_context_participants"),
    ],
)
async def test_codex_context_migration_rejects_unowned_tables_without_changes(db_setup, existing_tables):
    from sqlalchemy import inspect as sa_inspect

    parent = "20260913_000000_add_oidc_provider_flow"
    await to_thread.run_sync(lambda: run_upgrade(_DATABASE_URL, parent, bootstrap_legacy=False))
    async with SessionLocal() as session:
        for table in existing_tables:
            await session.execute(text(f"CREATE TABLE {table} (marker TEXT NOT NULL)"))
            await session.execute(text(f"INSERT INTO {table} (marker) VALUES ('preserve-me')"))
        await session.commit()
    with pytest.raises(RuntimeError, match="Refusing to adopt pre-existing context tables"):
        # Exercise the ownership migration itself. Independent upstream branches
        # may legitimately advance before a later upgrade-to-head failure.
        await to_thread.run_sync(
            lambda: run_upgrade(_DATABASE_URL, "20260905_120000_add_codex_context_ownership", bootstrap_legacy=False)
        )
    async with SessionLocal() as session:
        assert await session.scalar(text("SELECT version_num FROM alembic_version")) == parent
        for table in existing_tables:
            assert (await session.scalars(text(f"SELECT marker FROM {table}"))).all() == ["preserve-me"]
    engine = create_async_engine(_DATABASE_URL)
    try:
        async with engine.connect() as conn:
            tables = set(await conn.run_sync(lambda c: sa_inspect(c).get_table_names()))
            assert tables & {"codex_context_sessions", "codex_context_participants"} == set(existing_tables)
    finally:
        await engine.dispose()


async def test_model_source_pins_kind_expires_index_upgrade_downgrade_and_query_plan(tmp_path):
    """The dashboard's live thread-pin count rides the index instead of walking the table."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'pins-kind-expires.sqlite'}"
    parent = "20260910_020000_add_dashboard_role_mappings"
    # The subsequent overflow retirement drops this table. Inspect the index
    # while its owning revision is active, then verify the final head separately.
    await to_thread.run_sync(
        lambda: run_upgrade(db_url, "20260911_000000_model_source_pins_kind_expires_index", bootstrap_legacy=False)
    )
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            plan = (
                await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT count(*) FROM model_source_pins "
                        "WHERE kind = :kind AND expires_at > :now AND purge_at > :now"
                    ),
                    {"kind": "thread", "now": "2026-09-11 00:00:00"},
                )
            ).fetchall()
            assert "ix_model_source_pins_kind_expires_at" in str(plan)
            assert "SCAN model_source_pins" not in str(plan)
        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent))
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT count(*) FROM sqlite_master WHERE name='ix_model_source_pins_kind_expires_at'")
                )
                == 0
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert await to_thread.run_sync(lambda: check_schema_drift(db_url)) == ()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_guest_session_generation_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds the NOT NULL guest_session_generation counter seeded at 0;
    downgrade drops it; a final walk to head proves the single-head graph."""
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'guest-generation.sqlite'}"
    parent_revision = "20260910_010000_dashboard_spool_retention"
    target_revision = "20260908_000000_add_guest_session_generation"

    async def _dashboard_columns(engine) -> set[str]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("PRAGMA table_info('dashboard_settings')"))
            return {row[1] for row in rows}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert "guest_session_generation" not in await _dashboard_columns(engine)

        await to_thread.run_sync(lambda: run_upgrade(db_url, target_revision, bootstrap_legacy=False))
        assert "guest_session_generation" in await _dashboard_columns(engine)
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT guest_session_generation FROM dashboard_settings"))).all()
            assert all(row == (0,) for row in rows)

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        assert "guest_session_generation" not in await _dashboard_columns(engine)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert "guest_session_generation" in await _dashboard_columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_http_bridge_terminal_append_phase_migration_upgrade_and_downgrade(tmp_path):
    """The terminal-append phase is additive and defaults to ``pending``.

    A pre-migration operation can legitimately sit at ``completed`` with
    ``event_spool_complete = 0``: the relay publishes the operation state
    before appending the terminal transcript block, so that is the shape of
    every ordinary operation whose terminal append has not committed yet. Those
    rows must come out of the upgrade appendable — ``pending`` — because the
    column fences one dispatch's terminal write, and no legacy row carries such
    a fence. A final walk to head proves the revision sits on a single-head
    graph.
    """
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'http-bridge-terminal-append-phase.sqlite'}"
    parent_revision = "20260911_010000_merge_pin_index_and_affinity_heads"
    phase_revision = "20260911_020000_add_http_bridge_terminal_append_phase"
    table = "http_bridge_operations"
    column = "terminal_append_phase"

    def _columns(sync_conn):
        return {item["name"] for item in sa_inspect(sync_conn).get_columns(table)}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.connect() as conn:
            assert column not in await conn.run_sync(_columns)

        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_sessions (
                        id, session_key_kind, session_key_value, session_key_hash,
                        api_key_scope, owner_instance_id, owner_epoch, state,
                        created_at, updated_at, last_seen_at
                    ) VALUES (
                        'legacy-session', 'conversation', 'legacy-conversation', 'legacy-hash',
                        'legacy-scope', 'legacy-instance', 1, 'active',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operations (
                        operation_id, session_id, request_fingerprint, state,
                        event_bytes, event_spool_complete, spool_format,
                        created_at, updated_at
                    ) VALUES (
                        'legacy-incomplete-terminal', 'legacy-session', 'fp-incomplete', 'completed',
                        0, 0, 'rows_v1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    ), (
                        'legacy-replayable-terminal', 'legacy-session', 'fp-replayable', 'completed',
                        12, 1, 'rows_v1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, phase_revision, bootstrap_legacy=False))

        async with engine.connect() as conn:
            assert column in await conn.run_sync(_columns)
            phase_rows = (
                await conn.execute(text(f"SELECT operation_id, {column} FROM {table} ORDER BY operation_id"))
            ).all()
            phases = {str(row[0]): str(row[1]) for row in phase_rows}
        # Neither legacy shape had recorded a terminal transcript outcome, so
        # both stay appendable; the incomplete-spool row in particular must not
        # be fenced out of its own terminal append.
        assert phases == {
            "legacy-incomplete-terminal": "pending",
            "legacy-replayable-terminal": "pending",
        }

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        async with engine.connect() as conn:
            assert column not in await conn.run_sync(_columns)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_http_bridge_transcript_core_migration_upgrade_and_downgrade(tmp_path):
    """Transcript storage expands the operation row without wiring behavior."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'http-bridge-transcript-core.sqlite'}"
    revision = "20261212_020000_add_http_bridge_transcript_core"
    parent_revision = ScriptDirectory.from_config(_build_alembic_config(db_url)).get_revision(revision).down_revision
    assert isinstance(parent_revision, str)
    table = "http_bridge_operations"
    columns_added = (
        "transcript_version",
        "response_output_items_json",
        "response_output_items_complete",
        "response_replay_input_json",
        "response_replay_input_complete",
        "response_replay_input_turn_count",
    )
    indexes_added = (
        "idx_http_bridge_operations_session_state_created",
        "idx_http_bridge_operations_response_state",
    )

    async def _schema(engine):
        async with engine.connect() as conn:
            columns = {
                row[1]: {"notnull": row[3], "default": row[4]}
                for row in (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
            }
            indexes = {row[1] for row in (await conn.execute(text("PRAGMA index_list(http_bridge_operations)"))).all()}
            return columns, indexes

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        before_columns, before_indexes = await _schema(engine)
        assert all(column not in before_columns for column in columns_added)
        assert all(index not in before_indexes for index in indexes_added)

        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_sessions (
                        id, session_key_kind, session_key_value, session_key_hash,
                        api_key_scope, owner_instance_id, owner_epoch, state,
                        created_at, updated_at, last_seen_at
                    ) VALUES (
                        'legacy-transcript-session', 'conversation', 'legacy-transcript-conversation',
                        'legacy-transcript-hash', 'legacy-transcript-scope', 'legacy-transcript-instance',
                        1, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operations (
                        operation_id, session_id, request_fingerprint, state,
                        event_bytes, event_spool_complete, spool_format,
                        created_at, updated_at
                    ) VALUES (
                        'legacy-transcript-operation', 'legacy-transcript-session',
                        'legacy-transcript-fingerprint', 'completed',
                        0, 1, 'rows_v1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        after_columns, after_indexes = await _schema(engine)
        assert all(column in after_columns for column in columns_added)
        assert all(index in after_indexes for index in indexes_added)
        assert after_columns["transcript_version"]["notnull"] == 1
        assert after_columns["response_output_items_complete"]["notnull"] == 1
        assert after_columns["response_replay_input_complete"]["notnull"] == 1
        assert after_columns["response_replay_input_turn_count"]["notnull"] == 1
        async with engine.connect() as conn:
            legacy_values = (
                await conn.execute(
                    text(
                        """
                        SELECT transcript_version, response_output_items_json,
                               response_output_items_complete, response_replay_input_json,
                               response_replay_input_complete, response_replay_input_turn_count
                        FROM http_bridge_operations
                        WHERE operation_id = 'legacy-transcript-operation'
                        """
                    )
                )
            ).one()
        assert legacy_values == (0, None, 0, None, 0, 0)

        # A fork already using the transcript columns can also carry upstream's
        # independent merge stamp. Preserve the transcript when the ledgers converge.
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE http_bridge_operations SET transcript_version = 7"))
            await conn.execute(
                text("UPDATE alembic_version SET version_num = '20260914_010000_add_http_bridge_transcript_core'")
            )
            await conn.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:parent)"),
                {"parent": "20260918_000000_merge_scim_and_overflow_heads"},
            )
        remapped = await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        assert remapped.current_revision == revision
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT transcript_version FROM http_bridge_operations"))).scalar_one() == 7

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        reverted_columns, reverted_indexes = await _schema(engine)
        assert all(column not in reverted_columns for column in columns_added)
        assert all(index not in reverted_indexes for index in indexes_added)
        async with engine.connect() as conn:
            retained_operation = (
                await conn.execute(
                    text(
                        """
                        SELECT operation_id, state
                        FROM http_bridge_operations
                        WHERE operation_id = 'legacy-transcript-operation'
                        """
                    )
                )
            ).one()
        assert retained_operation == ("legacy-transcript-operation", "completed")

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        final_columns, final_indexes = await _schema(engine)
        assert all(column in final_columns for column in columns_added)
        assert all(index in final_indexes for index in indexes_added)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_79ee944f_transcript_core_upgrade_drops_obsolete_overflow_schema(tmp_path):
    """A database stamped at legacy 79ee944f runs the guarded overflow withdrawal on upgrade."""
    from sqlalchemy import inspect as sa_inspect

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'legacy-79ee944f-transcript.sqlite'}"
    pre_withdrawal_revision = "20260913_000000_add_oidc_provider_flow"
    transcript_columns = (
        "transcript_version",
        "response_output_items_json",
        "response_output_items_complete",
        "response_replay_input_json",
        "response_replay_input_complete",
        "response_replay_input_turn_count",
    )
    transcript_indexes = (
        "idx_http_bridge_operations_session_state_created",
        "idx_http_bridge_operations_response_state",
    )

    assert OLD_TO_NEW_REVISION_MAP["20260914_010000_add_http_bridge_transcript_core"] == pre_withdrawal_revision
    assert (
        OLD_TO_NEW_REVISION_MAP["20260914_000001_merge_scim_and_subscription_heads"]
        == "20260918_000000_merge_scim_and_overflow_heads"
    )
    assert (
        OLD_TO_NEW_REVISION_MAP["20260924_000000_merge_transcript_and_main_heads"]
        == "20260918_000000_merge_scim_and_overflow_heads"
    )

    await to_thread.run_sync(lambda: run_upgrade(db_url, pre_withdrawal_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        # Simulate legacy 79ee944f having upgraded from OIDC directly to
        # 20260914_010000_add_http_bridge_transcript_core without crossing the
        # subscription-overflow withdrawal or SCIM revisions.
        async with engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE http_bridge_operations ADD COLUMN transcript_version INTEGER NOT NULL DEFAULT 0")
            )
            await conn.execute(text("ALTER TABLE http_bridge_operations ADD COLUMN response_output_items_json TEXT"))
            await conn.execute(
                text(
                    "ALTER TABLE http_bridge_operations "
                    "ADD COLUMN response_output_items_complete BOOLEAN NOT NULL DEFAULT false"
                )
            )
            await conn.execute(text("ALTER TABLE http_bridge_operations ADD COLUMN response_replay_input_json TEXT"))
            await conn.execute(
                text(
                    "ALTER TABLE http_bridge_operations "
                    "ADD COLUMN response_replay_input_complete BOOLEAN NOT NULL DEFAULT false"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE http_bridge_operations "
                    "ADD COLUMN response_replay_input_turn_count INTEGER NOT NULL DEFAULT 0"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX idx_http_bridge_operations_session_state_created "
                    "ON http_bridge_operations (session_id, state, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX idx_http_bridge_operations_response_state "
                    "ON http_bridge_operations (response_id, state)"
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_sessions (
                        id, session_key_kind, session_key_value, session_key_hash,
                        api_key_scope, owner_instance_id, owner_epoch, state,
                        created_at, updated_at, last_seen_at
                    ) VALUES (
                        'legacy-79ee944f-session', 'conversation', 'legacy-79ee944f-conversation',
                        'legacy-79ee944f-hash', 'legacy-79ee944f-scope', 'legacy-79ee944f-instance',
                        1, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO http_bridge_operations (
                        operation_id, session_id, request_fingerprint, state,
                        event_bytes, event_spool_complete, spool_format,
                        transcript_version, created_at, updated_at
                    ) VALUES (
                        'legacy-79ee944f-operation', 'legacy-79ee944f-session',
                        'legacy-79ee944f-fingerprint', 'completed',
                        0, 1, 'rows_v1', 7, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text("UPDATE alembic_version SET version_num = '20260914_010000_add_http_bridge_transcript_core'")
            )

        def _snapshot(sync_conn):
            inspector = sa_inspect(sync_conn)
            return {
                "has_pins": inspector.has_table("model_source_pins"),
                "has_scim_tokens": inspector.has_table("dashboard_scim_tokens"),
                "settings_columns": {col["name"] for col in inspector.get_columns("dashboard_settings")},
                "identity_columns": {col["name"] for col in inspector.get_columns("dashboard_identities")},
                "op_columns": {col["name"] for col in inspector.get_columns("http_bridge_operations")},
                "op_indexes": {idx["name"] for idx in inspector.get_indexes("http_bridge_operations")},
            }

        async with engine.connect() as conn:
            before = await conn.run_sync(_snapshot)
        assert before["has_pins"] is True
        assert {"subscription_overflow_source_id", "subscription_overflow_drain_until"} <= before["settings_columns"]
        assert all(col in before["op_columns"] for col in transcript_columns)
        assert all(idx in before["op_indexes"] for idx in transcript_indexes)

        upgraded = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert upgraded.current_revision == _HEAD_REVISION

        async with engine.connect() as conn:
            after = await conn.run_sync(_snapshot)
            preserved_version = (
                await conn.execute(
                    text(
                        "SELECT transcript_version FROM http_bridge_operations "
                        "WHERE operation_id = 'legacy-79ee944f-operation'"
                    )
                )
            ).scalar_one()

        assert after["has_pins"] is False
        assert "subscription_overflow_source_id" not in after["settings_columns"]
        assert "subscription_overflow_drain_until" not in after["settings_columns"]
        assert after["has_scim_tokens"] is True
        assert "user_name" in after["identity_columns"]
        assert all(col in after["op_columns"] for col in transcript_columns)
        assert all(idx in after["op_indexes"] for idx in transcript_indexes)
        assert preserved_version == 7
        assert not await to_thread.run_sync(lambda: check_schema_drift(db_url))
    finally:
        await engine.dispose()


# begin bridge continuity abandonment


@pytest.mark.asyncio
async def test_bridge_continuity_abandonment_migration_upgrade_and_downgrade(tmp_path):
    """Upgrade adds both nullable retirement markers to ``http_bridge_sessions``;
    downgrade drops them; a final walk to head proves the revision sits on a single-head graph."""
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'bridge-abandonment.sqlite'}"
    revision = "20260911_060000_add_bridge_session_continuity_abandonment"
    columns_added = ("continuity_abandoned_at", "continuity_abandonment_scope")
    # Read the parent from the graph, not from a literal: a rebase onto a
    # newer main re-chains ``down_revision``.
    parent_revision = ScriptDirectory.from_config(_build_alembic_config(db_url)).get_revision(revision).down_revision
    assert isinstance(parent_revision, str)

    async def _columns(engine) -> dict[str, dict[str, object]]:
        async with engine.connect() as conn:
            result = await conn.execute(text("PRAGMA table_info(http_bridge_sessions)"))
            return {row[1]: {"notnull": row[3], "default": row[4]} for row in result.fetchall()}

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        before = await _columns(engine)
        assert all(column not in before for column in columns_added)

        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        after = await _columns(engine)
        for column in columns_added:
            # Nullable without a default: an existing row keeps hard ownership
            # until a writer retires it, which is what makes the rollout safe.
            assert after[column] == {"notnull": 0, "default": None}

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, parent_revision))
        reverted = await _columns(engine)
        assert all(column not in reverted for column in columns_added)

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        final = await _columns(engine)
        assert all(column in final for column in columns_added)
    finally:
        await engine.dispose()


# end bridge continuity abandonment


@pytest.mark.asyncio
async def test_accounts_email_lower_index_migration_round_trips_and_serves_lookup(tmp_path):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'accounts-email-lower-index.sqlite'}"
    parent_revision = "20260828_000000_add_accounts_chatgpt_identity_index"
    index_revision = "20260828_010000_add_accounts_email_lower_index"
    index_name = "idx_accounts_email_lower"

    async def _index_sql(engine) -> str | None:
        async with engine.connect() as conn:
            return (
                await conn.execute(
                    text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :index_name"),
                    {"index_name": index_name},
                )
            ).scalar_one_or_none()

    await to_thread.run_sync(lambda: run_upgrade(db_url, parent_revision, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        assert await _index_sql(engine) is None

        await to_thread.run_sync(lambda: run_upgrade(db_url, index_revision, bootstrap_legacy=False))
        index_sql = await _index_sql(engine)
        assert index_sql is not None
        assert "lower(email)" in index_sql.lower()

        async with engine.connect() as conn:
            query_plan = (
                await conn.execute(
                    text("EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE lower(email) = 'bundle@example.invalid'")
                )
            ).all()
        assert any(index_name in str(row) for row in query_plan)

        await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(db_url), parent_revision))
        assert await _index_sql(engine) is None

        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert await _index_sql(engine) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _is_postgresql_database_url(_DATABASE_URL),
    reason="PostgreSQL-only invalid normalized-email index repair test",
)
async def test_accounts_email_lower_index_migration_repairs_invalid_leftover_postgresql(db_setup):
    from alembic import command

    from app.db.migrate import _build_alembic_config

    parent_revision = "20260828_000000_add_accounts_chatgpt_identity_index"
    index_name = "idx_accounts_email_lower"

    await run_startup_migrations(_DATABASE_URL)
    await to_thread.run_sync(lambda: command.downgrade(_build_alembic_config(_DATABASE_URL), parent_revision))

    async with SessionLocal() as session:
        await session.execute(text(f"CREATE INDEX {index_name} ON accounts (email)"))
        await session.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"),
            {"name": index_name},
        )
        await session.commit()

    result = await run_startup_migrations(_DATABASE_URL)
    assert result.current_revision == _HEAD_REVISION

    async with SessionLocal() as session:
        indisvalid = (
            await session.execute(
                text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": index_name},
            )
        ).scalar_one()
        indexdef = (
            await session.execute(
                text("SELECT pg_get_indexdef(CAST(:name AS regclass))"),
                {"name": index_name},
            )
        ).scalar_one()

    assert indisvalid is True
    assert "lower((email)::text)" in indexdef.lower()


@pytest.mark.asyncio
async def test_cache_write_usage_migration_preserves_historical_rows(tmp_path):
    from alembic import command
    from alembic.script import ScriptDirectory

    from app.db.migrate import _build_alembic_config

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cache-write.sqlite'}"
    revision = "20260927_190000_add_cache_write_usage"
    config = _build_alembic_config(db_url)
    parent = ScriptDirectory.from_config(config).get_revision(revision).down_revision
    assert isinstance(parent, str)
    await to_thread.run_sync(lambda: run_upgrade(db_url, parent, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO request_logs "
                    "(request_id, requested_at, model, input_tokens, output_tokens, status, cost_usd) "
                    "VALUES ('historical', '2026-09-01 00:00:00', 'gpt-6-astra', 100000, 0, 'success', 1.0)"
                )
            )
        await to_thread.run_sync(lambda: run_upgrade(db_url, revision, bootstrap_legacy=False))
        async with engine.connect() as connection:
            for table in ("request_logs", "api_key_usage_reservations"):
                columns = (await connection.execute(text(f"PRAGMA table_info({table})"))).all()
                column = next(row for row in columns if row[1] == "cache_write_input_tokens")
                assert column[3:5] == (0, None)
            row = (
                await connection.execute(
                    text("SELECT cache_write_input_tokens, cost_usd FROM request_logs WHERE request_id = 'historical'")
                )
            ).one()
            assert tuple(row) == (None, 1.0)
        await to_thread.run_sync(lambda: command.downgrade(config, parent))
        async with engine.connect() as connection:
            for table in ("request_logs", "api_key_usage_reservations"):
                columns = (await connection.execute(text(f"PRAGMA table_info({table})"))).all()
                assert "cache_write_input_tokens" not in {row[1] for row in columns}
            assert (
                await connection.scalar(text("SELECT cost_usd FROM request_logs WHERE request_id = 'historical'"))
                == 1.0
            )
        result = await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert result.current_revision == _HEAD_REVISION
        assert not await to_thread.run_sync(lambda: check_schema_drift(db_url))
    finally:
        await engine.dispose()
