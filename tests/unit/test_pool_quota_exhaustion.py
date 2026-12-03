from __future__ import annotations

import pytest

from app.core.usage.quota import pool_quota_exhaustion


@pytest.mark.parametrize("windows", [[], [[]], [[500], []]])
def test_pool_quota_exhaustion_requires_evidence_on_every_eligible_account(windows):
    assert pool_quota_exhaustion(windows, reset_at=lambda deadline: deadline) is None


def test_pool_quota_exhaustion_uses_last_blocking_window_on_first_known_account():
    early = (300, "early short window")
    later = (1000, "later weekly window")
    returning = (700, "returning weekly window")
    accounts = [[early, (None, "unknown weekly window")], [early, later], [early, returning]]
    exhaustion = pool_quota_exhaustion(accounts, reset_at=lambda window: window[0])
    assert exhaustion is not None
    assert exhaustion.first_recovery == (700, returning)


def test_pool_quota_exhaustion_can_be_confirmed_without_any_reset():
    exhaustion = pool_quota_exhaustion([[500, None], [None]], reset_at=lambda deadline: deadline)
    assert exhaustion is not None
    assert exhaustion.first_recovery is None
