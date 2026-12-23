from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import Literal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core.clients.proxy import ProxyResponseError
from app.core.errors import openai_error
from app.core.openai.model_registry import get_model_registry
from app.core.types import JsonValue
from app.db.models import Account, AccountStatus, DashboardSettings, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import service as proxy_module
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.load_balancer import SelectionInputs
from tests.integration.test_http_responses_bridge import (
    _AcceptedOutputFreeCapacityErrorUpstreamWebSocket,
    _AcceptedOutputItemCapacityErrorUpstreamWebSocket,
    _ClosingBridgeUpstreamWebSocket,
    _FailingSendThenCloseUpstreamWebSocket,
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

    async def publish_catalog(
        self,
        *,
        exclude: Literal["model", "tier", "inactive"] | None = None,
        model_only_peer: tuple[str, str] | None = None,
    ) -> None:
        await _publish_catalog(self.owner, self.peer, exclude=exclude, model_only_peer=model_only_peer)
        self.cache.invalidate(propagate=False)

    async def set_owner_status(self, status: AccountStatus) -> None:
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == self.owner).values(status=status))
            await session.commit()
        self.cache.invalidate(propagate=False)

    def full_resend(self) -> list[JsonValue]:
        output = self.previous_response["output"]
        assert isinstance(output, list)
        return [*_HISTORY, output[0], _NEW_TURN]


async def _publish_catalog(
    owner: str,
    peer: str,
    *,
    exclude: Literal["model", "tier", "inactive"] | None = None,
    model_only_peer: tuple[str, str] | None = None,
) -> None:
    model = _make_upstream_model(_MODEL, raw={"service_tiers": [{"id": "priority", "name": "Priority"}]})
    owner_models = [model]
    if exclude == "model":
        owner_models = [_make_upstream_model("gpt-5.2")]
    elif exclude == "tier":
        owner_models = [replace(model, raw={})]
    # Both accounts serve the same key-scoped native pool. Use different
    # subscription plans so dropping the only inactive-plan advertiser changes
    # the plan fallback as well as the per-account catalog.
    per_plan = {"pro": [model]}
    per_account = {peer: ("pro", [model])}
    if exclude != "inactive":
        per_plan["plus"] = owner_models
        per_account[owner] = ("plus", owner_models)
    if model_only_peer is not None:
        account_id, plan = model_only_peer
        model_without_tier = [replace(model, raw={})]
        per_plan.setdefault(plan, model_without_tier)
        per_account[account_id] = (plan, model_without_tier)
    await get_model_registry().update(
        per_plan,
        per_account_results=per_account,
        active_account_plans={account: plan for account, (plan, _) in per_account.items()},
    )


@pytest_asyncio.fixture
async def scenario(async_client: AsyncClient, app_instance, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    owner = await _import_account(async_client, "synthetic-a", "a@example.invalid")
    peer = await _import_account(async_client, "synthetic-b", "b@example.invalid", plan_type="pro")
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
@pytest.mark.parametrize("case", ["owner-lost", "catalog-exclusion", "foreign-key", "foreign-key-one-account"])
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
        await scenario.set_owner_status(AccountStatus.PAUSED)
    elif case == "catalog-exclusion":
        await scenario.publish_catalog(exclude="model")
    else:
        # Do not supply the session alias here: only the other key owns this
        # previous response. A fully itemized body is not proof of ownership.
        # Two possible owners fail closed. A key with one account can only
        # use that account, so its request goes there.
        scope = (scenario.peer,) if case == "foreign-key-one-account" else (scenario.owner, scenario.peer)
        _, headers = await _scoped_key(async_client, *scope, name="foreign-owner-policy-key")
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
    elif case == "foreign-key-one-account":
        assert response.status_code == 200, response.text
        assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.peer]
    else:
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "resp_peer_next_1"
        assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.peer]
        assert len(scenario.opened[-1][1].sent_text) == 1
        sent = json.loads(scenario.opened[-1][1].sent_text[0])
        assert "previous_response_id" not in sent
        assert sent["input"] == [*_HISTORY, prior_assistant, _NEW_TURN]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "case"),
    [
        (AccountStatus.PAUSED, "move"),
        (AccountStatus.DEACTIVATED, "move"),
        (AccountStatus.REAUTH_REQUIRED, "move"),
        (AccountStatus.PAUSED, "tier-plan-move"),
        (AccountStatus.ACTIVE, "stay"),
        (AccountStatus.PAUSED, "empty-scope"),
        (AccountStatus.PAUSED, "anchored"),
        (AccountStatus.PAUSED, "delta"),
        (AccountStatus.PAUSED, "pending-tools"),
        (AccountStatus.PAUSED, "revoked-owner"),
        (AccountStatus.PAUSED, "pin"),
        (AccountStatus.PAUSED, "recorded-model-denial"),
        (AccountStatus.PAUSED, "recorded-tier-denial"),
    ],
)
async def test_smart_session_full_resend_after_inactive_owner_catalog_refresh(
    async_client: AsyncClient,
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
    status: AccountStatus,
    case: str,
) -> None:
    caplog.set_level(logging.INFO)
    should_move = case in {"move", "tier-plan-move"}
    # Policy excludes this owner and it is paused, so it cannot serve the turn
    # either way. The complete resend continues on an account policy allows.
    retires_owner = case in {"revoked-owner", "pin", "recorded-model-denial", "recorded-tier-denial"}
    model_only_plus_peer = None
    if case == "tier-plan-move":
        model_only_plus_peer = await _import_account(async_client, "synthetic-c", "c@example.invalid")
        updated = await async_client.patch(
            f"/api/api-keys/{scenario.key_id}",
            json={"assignedAccountIds": [scenario.owner, scenario.peer, model_only_plus_peer]},
        )
        assert updated.status_code == 200, updated.text
    if status != AccountStatus.ACTIVE:
        await scenario.set_owner_status(status)
        # Mirror a successful model refresh: it only includes active accounts.
        # Explicit denials are controls with an account catalog still present.
        if case == "recorded-model-denial":
            await scenario.publish_catalog(exclude="model")
        elif case == "recorded-tier-denial":
            await scenario.publish_catalog(exclude="tier")
        else:
            await scenario.publish_catalog(
                exclude="inactive", model_only_peer=(model_only_plus_peer, "plus") if model_only_plus_peer else None
            )
            registry = get_model_registry()
            snapshot = registry.get_snapshot()
            assert snapshot is not None and scenario.owner not in snapshot.account_plans
            if case == "tier-plan-move":
                assert registry.plan_types_for_model(_MODEL) == {"plus", "pro"}
                assert registry.plan_types_for_model_service_tier(_MODEL, "priority") == {"pro"}

    if case in {"empty-scope", "revoked-owner"}:
        assigned = scenario.owner if case == "empty-scope" else scenario.peer
        updated = await async_client.patch(f"/api/api-keys/{scenario.key_id}", json={"assignedAccountIds": [assigned]})
        assert updated.status_code == 200, updated.text
    elif case == "pin":
        scenario.dashboard.routing_strategy = "single_account"
        scenario.dashboard.single_account_id = scenario.peer

    old_id = scenario.previous_response["id"]
    history = scenario.full_resend()
    body = {**_REQUEST, "input": [_NEW_TURN] if case == "delta" else history}
    if case == "anchored":
        body["previous_response_id"] = old_id
    elif case == "pending-tools":
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord)
                .where(HttpBridgeSessionRecord.account_id == scenario.owner)
                .values(
                    latest_pending_tool_calls_json=json.dumps(
                        {"response_id": old_id, "calls": {"synthetic-call": "function_call"}}
                    )
                )
            )
            await session.commit()

    response = await async_client.post("/v1/responses", headers=scenario.headers, json=body)
    admission = "smart_previous_response" if case == "anchored" else "smart_session"
    assert f"stage=admission reason={admission}" in caplog.text
    if case not in {"anchored", "delta", "pending-tools"}:
        assert "outcome=client_unanchored_full_resend" in caplog.text
    assert "request_stage=follow_up" in caplog.text
    if should_move or case in {"empty-scope", "anchored", "delta", "pending-tools"}:
        request_id = response.headers["x-request-id"]
        assert f"continuity_owner_unavailable request_id={request_id!r} reason=inactive_owner_catalog" in caplog.text
        assert "reason=model_catalog" not in caplog.text
        assert "reason=service_tier" not in caplog.text
    assert ("event=inactive_owner_catalog_rebound" in caplog.text) == should_move
    if should_move or case == "stay":
        assert response.status_code == 200, response.text
        target = scenario.peer if should_move else scenario.owner
        assert [account for account, _ in scenario.opened] == [scenario.owner, target]
        assert len(scenario.opened[-1][1].sent_text) == 1
        sent = json.loads(scenario.opened[-1][1].sent_text[0])
        assert "previous_response_id" not in sent
        assert sent["input"] == history
        assert sent["model"] == _MODEL and sent["service_tier"] == _REQUEST["service_tier"]
        if should_move:
            next_response = await async_client.post(
                "/v1/responses",
                headers={"Authorization": scenario.headers["Authorization"]},
                json={**_REQUEST, "input": "Third turn", "previous_response_id": response.json()["id"]},
            )
            assert next_response.status_code == 200, next_response.text
            assert next_response.json()["id"] == "resp_peer_next_2"
            assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.peer]
    elif case in {"empty-scope", "anchored", "delta", "pending-tools"}:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert [account for account, _ in scenario.opened] == [scenario.owner]
    else:
        assert retires_owner
        assert response.status_code == 200, response.text
        assert [account for account, _ in scenario.opened] == [scenario.owner, scenario.peer]
        (sent_text,) = scenario.opened[-1][1].sent_text
        sent = json.loads(sent_text)
        assert "previous_response_id" not in sent
        assert sent["input"] == history
        assert "event=owner_retired_on_request" in caplog.text
    async with SessionLocal() as session:
        original = await session.scalar(
            select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.latest_response_id == old_id)
        )
        # A healthy owner may advance the original lane, but a refusal or fork
        # must leave its previous response owned by A.
        if retires_owner:
            assert original is None or original.account_id != scenario.owner or original.continuity_abandonment_scope
        elif case != "stay":
            assert original is not None and original.account_id == scenario.owner
            assert original.continuity_abandonment_scope is None


@pytest.mark.asyncio
async def test_smart_session_inactive_owner_fork_requires_peer_tier_catalog(
    async_client: AsyncClient, scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The excluded reauth owner is still in the routable account snapshot. It
    # has no catalog and would make selection fall back to plan-level routing.
    # The Pro peer that offers this tier is outside the grant; the in-scope
    # Pro peer does not offer it despite being on the same subscription plan.
    peer_without_tier = await _import_account(async_client, "synthetic-c", "c@example.invalid", plan_type="pro")
    updated = await async_client.patch(
        f"/api/api-keys/{scenario.key_id}", json={"assignedAccountIds": [scenario.owner, peer_without_tier]}
    )
    assert updated.status_code == 200, updated.text
    await scenario.set_owner_status(AccountStatus.REAUTH_REQUIRED)
    await scenario.publish_catalog(exclude="inactive", model_only_peer=(peer_without_tier, "pro"))
    registry = get_model_registry()
    assert registry.account_ids_for_model_service_tier(_MODEL, "priority") == {scenario.peer}
    assert registry.account_ids_for_model(_MODEL) == {scenario.peer, peer_without_tier}

    async def unexpected_connection(*args, **kwargs):
        pytest.fail("The fresh lane must not connect to a peer outside the key or tier policy")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", unexpected_connection)
    response = await async_client.post(
        "/v1/responses", headers=scenario.headers, json={**_REQUEST, "input": scenario.full_resend()}
    )
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw_at", ["connect", "forced-refresh", "initial-refresh", "connect-reselect"])
async def test_smart_session_inactive_owner_fork_checks_catalog_until_submission(
    async_client: AsyncClient, scenario: Scenario, monkeypatch: pytest.MonkeyPatch, withdraw_at: str
) -> None:
    replacement = None
    if withdraw_at in {"initial-refresh", "connect-reselect"}:
        replacement = await _import_account(async_client, "synthetic-c", "c@example.invalid", plan_type="pro")
        updated = await async_client.patch(
            f"/api/api-keys/{scenario.key_id}",
            json={"assignedAccountIds": [scenario.owner, scenario.peer, replacement]},
        )
        assert updated.status_code == 200, updated.text
    await scenario.set_owner_status(AccountStatus.PAUSED)
    await scenario.publish_catalog(exclude="inactive")
    peer_header = (await _get_account(scenario.peer)).chatgpt_account_id
    refused_upstream = _FakeBridgeUpstreamWebSocket("resp_catalog_refused")
    upstream = _FakeBridgeUpstreamWebSocket("resp_catalog_test")
    attempts: list[str] = []

    async def withdraw_tier() -> None:
        model = _make_upstream_model(_MODEL)
        per_account = {scenario.peer: ("pro", [model])}
        if replacement is not None:
            model = _make_upstream_model(_MODEL, raw={"service_tiers": [{"id": "priority", "name": "Priority"}]})
            per_account[replacement] = ("pro", [model])
        await get_model_registry().update(
            {"pro": [model]},
            per_account_results=per_account,
            active_account_plans={account_id: plan for account_id, (plan, _) in per_account.items()},
        )
        scenario.cache.invalidate(propagate=False)
        assert get_model_registry().account_ids_for_model_service_tier(_MODEL, "priority") == (
            {replacement} if replacement is not None else set()
        )

    async def ensure_fresh(self, target, *, force=False, **kwargs):
        if force or (withdraw_at == "initial-refresh" and target.id == scenario.peer):
            await withdraw_tier()
        return target

    async def connect(headers, access_token, account_id_header, **kwargs):
        attempts.append(account_id_header)
        if withdraw_at in {"connect", "connect-reselect"} and len(attempts) == 1:
            await withdraw_tier()
            return refused_upstream
        if withdraw_at == "forced-refresh" and len(attempts) == 1:
            raise ProxyResponseError(401, openai_error("invalid_api_key", "Synthetic upstream credential expiry"))
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await async_client.post(
        "/v1/responses", headers=scenario.headers, json={**_REQUEST, "input": scenario.full_resend()}
    )
    assert not refused_upstream.sent_text
    if withdraw_at in {"connect", "connect-reselect"}:
        assert refused_upstream.closed
    if replacement is not None:
        assert response.status_code == 200, response.text
        replacement_header = (await _get_account(replacement)).chatgpt_account_id
        assert attempts == (
            [peer_header, replacement_header] if withdraw_at == "connect-reselect" else [replacement_header]
        )
        (sent_text,) = upstream.sent_text
        sent = json.loads(sent_text)
        assert "previous_response_id" not in sent
        assert sent["input"] == scenario.full_resend()
        assert sent["model"] == _MODEL and sent["service_tier"] == "priority"
    else:
        assert attempts == [peer_header]
        assert not upstream.sent_text
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["accepted", "ambiguous"])
async def test_smart_session_inactive_owner_fork_does_not_resubmit(
    async_client: AsyncClient, scenario: Scenario, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    backup = await _import_account(async_client, "synthetic-c", "c@example.invalid", plan_type="pro")
    updated = await async_client.patch(
        f"/api/api-keys/{scenario.key_id}", json={"assignedAccountIds": [scenario.owner, scenario.peer, backup]}
    )
    assert updated.status_code == 200, updated.text
    await scenario.set_owner_status(AccountStatus.PAUSED)
    await scenario.publish_catalog(exclude="inactive")
    upstream = (
        _AcceptedOutputFreeCapacityErrorUpstreamWebSocket()
        if failure == "accepted"
        else _FailingSendThenCloseUpstreamWebSocket("resp_peer_ambiguous")
    )
    peer_header = (await _get_account(scenario.peer)).chatgpt_account_id
    attempts: list[str] = []

    async def connect(headers, access_token, account_id_header, **kwargs):
        attempts.append(account_id_header)
        assert attempts == [peer_header], "neither the peer nor the backup may receive a second attempt"
        # Make the backup eligible before the submit outcome becomes accepted
        # or ambiguous, without making the first peer selection nondeterministic.
        model = _make_upstream_model(_MODEL, raw={"service_tiers": [{"id": "priority", "name": "Priority"}]})
        await get_model_registry().update(
            {"pro": [model]},
            per_account_results={scenario.peer: ("pro", [model]), backup: ("pro", [model])},
            active_account_plans={scenario.peer: "pro", backup: "pro"},
        )
        scenario.cache.invalidate(propagate=False)
        return upstream

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await async_client.post(
        "/v1/responses", headers=scenario.headers, json={**_REQUEST, "input": scenario.full_resend(), "stream": True}
    )
    assert attempts == [peer_header]
    assert len(upstream.sent_text) == 1
    if failure == "accepted":
        assert response.status_code == 200, response.text
        assert '"type":"response.created"' in response.text
        assert '"code":"server_is_overloaded"' in response.text
    else:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] in {"upstream_unavailable", "stream_incomplete"}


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
