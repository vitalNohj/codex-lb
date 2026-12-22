"""merge fork head with upstream v1.25.0-beta.9 (main 60605311f) migration heads

Revision ID: 20261222_000000_merge_fork_and_upstream_dec_heads
Revises: 20261216_000000_add_usage_account_rollup_dimension, 20261219_010000_merge_portable_bundle_and_main_heads
Create Date: 2026-12-22
"""

from __future__ import annotations

revision = "20261222_000000_merge_fork_and_upstream_dec_heads"
down_revision = (
    "20261216_000000_add_usage_account_rollup_dimension",
    "20261219_010000_merge_portable_bundle_and_main_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    return


def downgrade() -> None:
    return
