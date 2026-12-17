"""add the usage-account dimension to the hourly and daily usage rollups

Sidecar requests (Claude/xAI through CLIProxyAPI, OpenRouter, OrcaRouter,
OpenAI-compatible endpoints) carry no Codex ``account_id``, so the permanent
usage rollups folded them all under the NULL-account sentinel and the
per-account lifetime numbers left them out. This revision adds a
``usage_account`` primary-key dimension to ``request_usage_hourly_rollups``
and ``request_usage_daily_rollups`` (see
``usage_time_rollup.usage_account_identity``) and the backfill watermark
``account_usage_rollup_state.usage_account_backfilled_through``.

DDL only: existing rows get the pending value '' and the epoch watermark, and
the runtime usage-account backfill (``usage_account_backfill``) attributes
them in paced slices, so this revision never blocks startup on data work.
Adding a primary-key column rebuilds both tables on SQLite (batch mode); the
tables hold one row per hour or day and dimension group, so the copy is
small.

Stop old replicas first: earlier releases upsert these tables on the old
key, which no longer matches a unique constraint, so their writes fail (and
roll back, losing nothing) until they stop. See
docs/deployment/kubernetes.md.

Revision ID: 20261216_000000_add_usage_account_rollup_dimension
Revises: 20261104_000000_retry_unpriced_external_prices
Create Date: 2026-12-16
"""

from __future__ import annotations

import warnings

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision = "20261216_000000_add_usage_account_rollup_dimension"
down_revision = "20261104_000000_retry_unpriced_external_prices"
branch_labels = None
depends_on = None

_COLUMN = "usage_account"
_TABLES = (
    ("request_usage_hourly_rollups", "bucket_epoch"),
    ("request_usage_daily_rollups", "day_epoch"),
)
_SHARED_KEY = ("account_id", "api_key_id", "model", "service_tier", "request_kind", "is_deleted")
_STATE_TABLE = "account_usage_rollup_state"
_WATERMARK_COLUMN = "usage_account_backfilled_through"


def _columns(connection: Connection, table_name: str) -> set[str]:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table_name):
        return set()
    return {str(column["name"]) for column in inspector.get_columns(table_name) if column.get("name") is not None}


def _add_dimension(connection: Connection, table_name: str, epoch_column: str) -> None:
    columns = _columns(connection, table_name)
    if not columns or _COLUMN in columns:
        return
    key = [epoch_column, *_SHARED_KEY, _COLUMN]
    pk_name = sa.inspect(connection).get_pk_constraint(table_name).get("name")
    column = sa.Column(_COLUMN, sa.String(), server_default=sa.text("''"), nullable=False)
    if connection.dialect.name == "sqlite":
        # SQLite cannot alter a primary key in place: rebuild the table. The
        # rebuild reflects the old key columns as primary_key=True and then
        # widens the key; SQLAlchemy warns about exactly that replacement.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*specifies columns .* as primary_key=True.*")
            with op.batch_alter_table(table_name, recreate="always") as batch_op:
                batch_op.add_column(column)
                batch_op.create_primary_key(pk_name or f"{table_name}_pkey", key)
        return
    op.add_column(table_name, column)
    if pk_name:
        op.drop_constraint(pk_name, table_name, type_="primary")
    op.create_primary_key(pk_name or f"{table_name}_pkey", table_name, key)


def upgrade() -> None:
    bind = op.get_bind()
    for table_name, epoch_column in _TABLES:
        _add_dimension(bind, table_name, epoch_column)

    state_columns = _columns(bind, _STATE_TABLE)
    if state_columns and _WATERMARK_COLUMN not in state_columns:
        with op.batch_alter_table(_STATE_TABLE) as batch_op:
            batch_op.add_column(
                sa.Column(
                    _WATERMARK_COLUMN,
                    sa.DateTime(),
                    server_default=sa.text("'1970-01-01 00:00:00'"),
                    nullable=False,
                )
            )


def downgrade() -> None:
    # Non-destructive no-op (Kody rule: Do Not Destructively Downgrade Data
    # Without Write Provenance). Once the fold or the backfill has split a
    # group by usage account, dropping the column would leave duplicate
    # primary keys; merging them back is a data rewrite of the permanent
    # lifetime store. Older revisions write '' through the server default,
    # which the new code treats as a pending row.
    pass
