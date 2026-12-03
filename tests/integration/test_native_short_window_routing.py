from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from app.core.cache.invalidation import get_cache_invalidation_poller
from app.core.openai.model_registry import ModelRegistry
from app.core.usage.refresh_policy import usage_freshness_horizon_seconds
from app.db.models import AccountStatus
from app.db.session import SessionLocal
from app.modules.proxy import service as proxy_module
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage.repository import UsageRepository
from tests.integration.test_http_responses_bridge import (
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bridge", "case"),
    [
        (False, "healthy"),
        (False, "exhausted"),
        (False, "paused"),
        (False, "new-key"),
        (True, "healthy"),
        (True, "exhausted"),
        (True, "paused"),
        (True, "new-key"),
        (True, "unknown-reset"),
        (True, "stale-exhaustion"),
        (True, "at-one-hour"),
        (True, "over-one-hour"),
        (True, "scope"),
        (True, "model"),
        (True, "all-exhausted"),
        (True, "weekly-unusable"),
        (True, "single-account"),
    ],
    ids=lambda value: ("bridge" if value else "raw") if isinstance(value, bool) else value,
)
async def test_native_short_window_with_soft_affinity(async_client, monkeypatch, bridge, case):
    first = await _import_account(async_client, "account_a", "a@example.com")
    second = await _import_account(async_client, "account_b", "b@example.com")
    dashboard = _make_dashboard_settings()
    if case == "single-account":
        dashboard.routing_strategy = "single_account"
        dashboard.single_account_id = first
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=bridge), dashboard_settings=dashboard)
    wall_time = int(time.time())
    monkeypatch.setattr(time, "time", lambda: wall_time)
    reset_at = wall_time + 7200

    async def sample(account_id: str, primary: float, weekly: float | None, *, reset: int | None) -> None:
        async with SessionLocal() as session:
            usage = UsageRepository(session)
            recorded_at = datetime.fromtimestamp(wall_time, timezone.utc).replace(tzinfo=None)
            await usage.add_entry(
                account_id, primary, recorded_at=recorded_at, window="primary", window_minutes=300, reset_at=reset
            )
            await usage.add_entry(
                account_id,
                0.0 if weekly is None else weekly,
                recorded_at=recorded_at,
                window="secondary",
                window_minutes=None if weekly is None else 10080,
                reset_at=None if weekly is None else wall_time + 5 * 86400,
            )
        # Run the real callback that refreshes the usage view on every replica.
        get_account_selection_cache().invalidate()
        poller = get_cache_invalidation_poller()
        assert poller is not None
        assert await poller._poll_once()

    await sample(first, 20.0, 31.0, reset=reset_at)
    await sample(second, 30.0, 45.0, reset=reset_at)
    if case == "model":
        registry = ModelRegistry(ttl_seconds=60.0)
        template = registry.get_models_with_fallback()["gpt-5.3-codex-spark"]
        requested_model = replace(template, slug="gpt-5.1")
        different_model = replace(template, slug="gpt-5.2")
        await registry.update(
            {"plus": [requested_model, different_model]},
            per_account_results={first: ("plus", [requested_model]), second: ("plus", [different_model])},
            active_account_plans={first: "plus", second: "plus"},
        )
        monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)
        monkeypatch.setattr("app.modules.proxy._service.support.get_model_registry", lambda: registry)
    response = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert response.status_code == 200, response.text
    response = await async_client.post(
        "/api/api-keys/",
        json={"name": "fixture", "assignedAccountIds": [first] if case == "scope" else [first, second]},
    )
    assert response.status_code == 200
    headers = {"Authorization": f"Bearer {response.json()['key']}"}
    if case == "scope":
        other_key = await async_client.post("/api/api-keys/", json={"name": "other", "assignedAccountIds": [second]})
        assert other_key.status_code == 200

    attempts: list[str | None] = []
    dials: list[str | None] = []
    messages: list[dict] = []

    class Upstream(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            attempts.append(self.response_id_prefix)
            messages.append(json.loads(text))
            await super().send_text(text)

    async def dial(_headers, _token, account_id, **_kwargs):
        assert bridge
        dials.append(account_id)
        return Upstream(response_id_prefix=account_id)

    async def raw(_payload, _headers, _token, account_id, **_kwargs):
        assert not bridge
        attempts.append(account_id)
        response = {
            "type": "response.completed",
            "response": {
                "id": f"resp_fixture_{len(attempts)}",
                "object": "response",
                "status": "completed",
                "output": [],
            },
        }
        yield f"data: {json.dumps(response)}\n\n"

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", dial)
    monkeypatch.setattr(proxy_module, "core_stream_responses", raw)
    payload = {"model": "gpt-5.1", "input": "synthetic turn", "stream": True, "prompt_cache_key": "affinity"}
    seed = await async_client.post("/v1/responses", headers=headers, json=payload)
    assert seed.status_code == 200, seed.text
    assert attempts == ["account_a"]

    first_reset = {"at-one-hour": wall_time + 3600, "over-one-hour": wall_time + 3601, "unknown-reset": None}.get(
        case, reset_at
    )
    if case != "healthy":
        await sample(first, 100.0, None if case == "weekly-unusable" else 31.0, reset=first_reset)
    if case in {"all-exhausted", "weekly-unusable"}:
        await sample(second, 100.0, 100.0 if case == "weekly-unusable" else 45.0, reset=wall_time + 5400)
    if case == "stale-exhaustion":
        wall_time += usage_freshness_horizon_seconds() + 1
    if case == "paused":
        response = await async_client.post(f"/api/accounts/{first}/pause")
        assert response.status_code == 200
    if case == "new-key":
        payload["prompt_cache_key"] = "fresh-affinity"
    follow_up = await async_client.post("/v1/responses", headers=headers, json=payload)

    assert (await _get_account(first)).status == (AccountStatus.PAUSED if case == "paused" else AccountStatus.ACTIVE)
    if case in {"all-exhausted", "weekly-unusable", "scope", "model"}:
        assert follow_up.status_code == 429, follow_up.text
        error = follow_up.json()["error"]
        assert error["code"] == "usage_limit_reached"
        expected_reset = {"all-exhausted": wall_time + 5400, "weekly-unusable": None}.get(case, reset_at)
        assert error.get("resets_at") == expected_reset
        assert dials == attempts == ["account_a"]
        return

    assert follow_up.status_code == 200, follow_up.text
    preserve_warm_account = {"healthy", "unknown-reset", "stale-exhaustion", "at-one-hour", "single-account"}
    expected = "account_a" if case in preserve_warm_account else "account_b"
    assert attempts == ["account_a", expected]
    if bridge:
        assert dials == (["account_a"] if expected == "account_a" else ["account_a", "account_b"])
    if not (bridge and case == "exhausted"):
        return

    # Keep the substitute warm, but do not rewrite the first account's previous-response owner.
    multipart = [{"role": "user", "content": [{"type": "input_text", "text": part} for part in ("one", "two")]}]
    tools = [{"type": "function", "name": "fixture_tool", "parameters": {"type": "object", "properties": {}}}]
    repeat = await async_client.post(
        "/v1/responses", headers=headers, json={**payload, "input": multipart, "tools": tools}
    )
    assert repeat.status_code == 200, repeat.text
    assert attempts == ["account_a", "account_b", "account_b"]
    assert messages[-1]["input"][0]["content"] == multipart[0]["content"]
    assert messages[-1]["tools"] == tools
    assert not messages[-1].get("previous_response_id")

    unauthorized = await async_client.post("/v1/responses", json=payload)
    assert unauthorized.status_code == 401, unauthorized.text
    assert attempts == ["account_a", "account_b", "account_b"]

    continuation = await async_client.post(
        "/v1/responses",
        headers={**headers, "x-codex-turn-state": seed.headers["x-codex-turn-state"]},
        json={**payload, "previous_response_id": "account_a_1"},
    )
    assert continuation.status_code == 200, continuation.text
    assert attempts[-1] == "account_a"
    assert messages[-1]["previous_response_id"] == "account_a_1"

    # The sample rolls over at the actual refill; no admin pause or unpause.
    wall_time = reset_at
    await sample(first, 0.0, 31.0, reset=wall_time + 5 * 3600)
    recovered = await async_client.post("/v1/responses", headers=headers, json=payload)
    assert recovered.status_code == 200, recovered.text
    assert attempts == ["account_a", "account_b", "account_b", "account_a", "account_a"]
    assert dials == ["account_a", "account_b"]
