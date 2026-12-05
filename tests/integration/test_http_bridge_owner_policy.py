from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import Literal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core.openai.model_registry import get_model_registry
from app.core.types import JsonValue
from app.db.models import Account, AccountStatus, DashboardSettings, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import service as proxy_module
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.load_balancer import SelectionInputs
from tests.integration.test_http_responses_bridge import (
    _AcceptedOutputItemCapacityErrorUpstreamWebSocket,
    _ClosingBridgeUpstreamWebSocket,
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
)
from tests.integration.test_responses_pool_exhaustion import _scoped_key
from tests.integration.test_v1_models import _make_upstream_model

pytestmark = pytest.mark.integration
_MODEL = "gpt-6.2-sol"
_HISTORY: list[JsonValue] = [{"role": "user", "content": [{"type": "input_text", "text": "First turn"}]}]
_NEW_TURN: JsonValue = {"role": "user", "content": [{"type": "input_text", "text": "Second turn"}]}
_REQUEST = {"model": _MODEL, "service_tier": "priority", "store": False}


@dataclass
class Scenario:
    owner: str
    peer: str
    key_id: str
    headers: dict[str, str]
    dashboard: DashboardSettings
    opened: list[tuple[str, _FakeBridgeUpstreamWebSocket]]
    cache: AccountSelectionCache
    previous_response: dict[str, JsonValue]

    async def publish_catalog(self, *, exclude: Literal["model", "tier"] | None = None) -> None:
        await _publish_catalog(self.owner, self.peer, exclude=exclude)
        self.cache.invalidate(propagate=False)


async def _publish_catalog(owner: str, peer: str, *, exclude: Literal["model", "tier"] | None = None) -> None:
    model = _make_upstream_model(_MODEL, raw={"service_tiers": [{"id": "priority", "name": "Priority"}]})
    owner_models = [model]
    if exclude == "model":
        owner_models = [_make_upstream_model("gpt-5.2")]
    elif exclude == "tier":
        owner_models = [replace(model, raw={})]
    await get_model_registry().update(
        {"plus": [model]},
        per_account_results={owner: ("plus", owner_models), peer: ("plus", [model])},
        active_account_plans={owner: "plus", peer: "plus"},
    )


@pytest_asyncio.fixture
async def scenario(async_client: AsyncClient, app_instance, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    owner = await _import_account(async_client, "synthetic-a", "a@example.invalid")
    peer = await _import_account(async_client, "synthetic-b", "b@example.invalid")
    owner_header = (await _get_account(owner)).chatgpt_account_id
    peer_header = (await _get_account(peer)).chatgpt_account_id
    key_id, headers = await _scoped_key(async_client, owner, name="owner-policy-test")
    dashboard.api_key_auth_enabled = True
    headers["session_id"] = "synthetic-session"
    await _publish_catalog(owner, peer)
    service = get_proxy_service_for_app(app_instance)
    cache = AccountSelectionCache(ttl_seconds=60)
    monkeypatch.setattr(service._load_balancer, "_selection_inputs_cache", cache)
    opened: list[tuple[str, _FakeBridgeUpstreamWebSocket]] = []

    async def ensure_fresh(self, target, **kwargs):
        return target

    async def connect(headers, access_token, account_id_header, **kwargs):
        assert account_id_header in {owner_header, peer_header}
        account = owner if account_id_header == owner_header else peer
        socket = (
            _ClosingBridgeUpstreamWebSocket("resp_owner_first")
            if not opened
            else _FakeBridgeUpstreamWebSocket(f"resp_{'owner' if account == owner else 'peer'}_next")
        )
        opened.append((account, socket))
        return socket

    async def unexpected_raw(*args, **kwargs):
        pytest.fail("smart session unexpectedly used raw upstream HTTP")
        yield  # pragma: no cover

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", unexpected_raw)
    first = await async_client.post("/v1/responses", headers=headers, json={**_REQUEST, "input": _HISTORY})
    assert first.status_code == 200, first.text
    assert first.json()["id"] == "resp_owner_first_1"
    assert [account for account, _ in opened] == [owner]
    # The first socket closes after response.completed. Retain the real durable
    # owner, but make the fresh selector evaluate the new policy on turn two.
    updated = await async_client.patch(f"/api/api-keys/{key_id}", json={"assignedAccountIds": [owner, peer]})
    assert updated.status_code == 200, updated.text
    return Scenario(owner, peer, key_id, headers, dashboard, opened, cache, first.json())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["valid", "invalidation", "churn", "catalog", "tier", "scope", "pin", "paused", "missing"]
)
async def test_smart_bridge_required_owner_policy(
    async_client: AsyncClient,
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    caplog.set_level(logging.INFO)
    if change in {"catalog", "invalidation", "churn"}:
        await scenario.publish_catalog(exclude="model")
    elif change == "tier":
        await scenario.publish_catalog(exclude="tier")
    elif change == "scope":
        updated = await async_client.patch(
            f"/api/api-keys/{scenario.key_id}", json={"assignedAccountIds": [scenario.peer]}
        )
        assert updated.status_code == 200, updated.text
    elif change == "pin":
        scenario.dashboard.routing_strategy = "single_account"
        scenario.dashboard.single_account_id = scenario.peer
    elif change == "paused":
        async with SessionLocal() as session:
            await session.execute(update(Account).values(status=AccountStatus.PAUSED))
            await session.commit()
        scenario.cache.invalidate(propagate=False)

    loads: list[set[str]] = []
    set_cached_inputs = scenario.cache.set

    async def observe_selection_load(data: SelectionInputs, *args, **kwargs) -> None:
        loads.append({account.id for account in data.accounts})
        # Catalog commits can land after the old filters ran, but before the
        # loader publishes its result. Churn removes the owner again during
        # the second read, so an invalidated positive result must not win.
        if change in {"invalidation", "churn"} and len(loads) == 1:
            await scenario.publish_catalog()
        elif change == "churn" and len(loads) == 2:
            await scenario.publish_catalog(exclude="model")
        await set_cached_inputs(data, *args, **kwargs)

    monkeypatch.setattr(scenario.cache, "set", observe_selection_load)

    response = await async_client.post(
        "/v1/responses",
        headers=scenario.headers if change != "missing" else {"Authorization": scenario.headers["Authorization"]},
        json={
            **_REQUEST,
            "input": [_NEW_TURN],
            **({"previous_response_id": "resp_missing"} if change == "missing" else {}),
        },
    )
    admission_reason = "smart_previous_response" if change == "missing" else "smart_session"
    assert f"stage=admission reason={admission_reason}" in caplog.text
    if change in {"invalidation", "churn"}:
        assert loads == [{scenario.peer}, {scenario.owner, scenario.peer}], response.text
    elif change == "valid":
        assert loads[0] == {scenario.owner, scenario.peer}
    elif change == "paused":
        assert loads[0] == set()
    elif change != "missing":
        assert loads[0] == {scenario.peer}
    if change in {"valid", "invalidation"}:
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "resp_owner_next_1"
        assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.owner]
        sent = json.loads(scenario.opened[-1][1].sent_text[0])
        assert sent["previous_response_id"] == scenario.previous_response["id"]
    elif change in {"paused", "missing"}:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert [account for account, _ in scenario.opened] == [scenario.owner]
        async with SessionLocal() as session:
            durable = await session.scalar(
                select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == scenario.owner)
            )
            assert durable is not None and durable.continuity_abandonment_scope is None
    else:
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "continuity_owner_policy_conflict"
        assert "retry-after" not in response.headers
        assert "resets_at" not in response.json()["error"]
        assert [account for account, _ in scenario.opened] == [scenario.owner]
        rejection = {
            "catalog": "model_catalog",
            "tier": "service_tier",
            "scope": "key_account_scope",
            "pin": "single_account",
            "churn": "selection_snapshot_changed",
        }[change]
        assert [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("continuity_owner_policy_conflict request_id=")
        ] == [f"continuity_owner_policy_conflict request_id={response.headers['x-request-id']!r} reason={rejection}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["owner-lost", "catalog-exclusion", "foreign-key"])
async def test_smart_session_verified_full_resend_respects_policy(
    async_client: AsyncClient, scenario: Scenario, case: str
) -> None:
    output = scenario.previous_response["output"]
    assert isinstance(output, list)
    prior_assistant = output[0]
    full_resend = [
        *_HISTORY,
        {"type": "reasoning", "id": "synthetic-rs", "summary": [], "encrypted_content": "synthetic-opaque-state"},
        prior_assistant,
        _NEW_TURN,
    ]
    body = {**_REQUEST, "input": full_resend}
    headers = scenario.headers
    if case == "owner-lost":
        async with SessionLocal() as session:
            await session.execute(
                update(Account).where(Account.id == scenario.owner).values(status=AccountStatus.PAUSED)
            )
            await session.commit()
        scenario.cache.invalidate(propagate=False)
    elif case == "catalog-exclusion":
        await scenario.publish_catalog(exclude="model")
    else:
        # Do not supply the session alias here: only the other key owns this
        # previous response. A fully itemized body is not proof of ownership.
        _, headers = await _scoped_key(async_client, scenario.peer, name="foreign-owner-policy-key")
        body["previous_response_id"] = scenario.previous_response["id"]

    response = await async_client.post("/v1/responses", headers=headers, json=body)
    if case == "catalog-exclusion":
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "continuity_owner_policy_conflict"
        assert [account for account, _ in scenario.opened] == [scenario.owner]
    elif case == "foreign-key":
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert [account for account, _ in scenario.opened] == [scenario.owner]
    else:
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "resp_peer_next_1"
        assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.peer]
        assert len(scenario.opened[-1][1].sent_text) == 1
        sent = json.loads(scenario.opened[-1][1].sent_text[0])
        assert "previous_response_id" not in sent
        assert sent["input"] == [*_HISTORY, prior_assistant, _NEW_TURN]


@pytest.mark.asyncio
async def test_smart_session_does_not_move_an_accepted_turn_after_output(
    async_client: AsyncClient, scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _AcceptedOutputItemCapacityErrorUpstreamWebSocket()
    attempts: list[str] = []

    async def connect(headers, access_token, account_id_header, **kwargs):
        attempts.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await async_client.post(
        "/v1/responses", headers=scenario.headers, json={**_REQUEST, "input": [_NEW_TURN], "stream": True}
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    event_types = [event["type"] for event in events]
    assert "response.created" in event_types
    assert "response.output_item.added" in event_types
    assert events[-1]["type"] == "response.failed", events[-1]
    assert events[-1]["response"]["error"]["code"] == "server_is_overloaded"
    assert attempts == [(await _get_account(scenario.owner)).chatgpt_account_id]
    assert len(upstream.sent_text) == 1
