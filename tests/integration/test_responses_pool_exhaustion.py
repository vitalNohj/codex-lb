from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from app.core.types import JsonValue
from app.core.utils.sse import format_sse_event
from app.db.models import Account, AccountStatus, ApiKeyLimit, ApiKeyUsageReservation
from app.db.session import SessionLocal
from app.modules.proxy import service as proxy_module
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.rate_limit_cache import get_rate_limit_headers_cache
from app.modules.usage.repository import UsageRepository
from tests.integration.test_claude_sidecar_routing import (
    _chat,
    _enabled_auth,
    _fresh_cliproxy_route_memory,  # noqa: F401
    _hold_every_auth_until,
    _store_quota_snapshot,
)
from tests.integration.test_cliproxy_xai_native_responses import (  # noqa: F401
    _xai_request,
    fake_cliproxy,
    sidecar_enabled,
)
from tests.integration.test_http_responses_bridge import (
    _FakeBridgeUpstreamWebSocket,
    _FakeUpstreamMessage,
    _import_account,
    _install_bridge_settings,
)
from tests.integration.test_openrouter_sidecar_routing import fake_openrouter, openrouter_enabled  # noqa: F401

pytestmark = pytest.mark.integration
_RESPONSES = {"model": "gpt-5.1", "input": "hello", "stream": True}


async def _scoped_key(
    async_client: AsyncClient, *account_ids: str, name: str = "scoped-quota"
) -> tuple[str, dict[str, str]]:
    response = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert response.status_code == 200
    response = await async_client.post(
        "/api/api-keys/",
        json={
            "name": name,
            "assignedAccountIds": list(account_ids),
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 10000}],
        },
    )
    assert response.status_code == 200
    return response.json()["id"], {"Authorization": f"Bearer {response.json()['key']}"}


async def _key_usage(key_id: str) -> tuple[int | None, list[str]]:
    async with SessionLocal() as session:
        counter = await session.scalar(select(ApiKeyLimit.current_value).where(ApiKeyLimit.api_key_id == key_id))
        statuses = await session.scalars(
            select(ApiKeyUsageReservation.status).where(ApiKeyUsageReservation.api_key_id == key_id)
        )
        return counter, sorted(statuses)


def _install_native_upstreams(
    monkeypatch: pytest.MonkeyPatch, frames: Callable[[str], list[dict[str, JsonValue]]]
) -> None:
    async def fresh(self, target, **kwargs):
        return target

    async def raw(payload, headers, access_token, account_id, **kwargs):
        for frame in frames(account_id):
            yield format_sse_event(frame)

    async def connect(headers, access_token, account_id_header, **kwargs):
        class BridgeUpstream(_FakeBridgeUpstreamWebSocket):
            async def send_text(self, text: str) -> None:
                self.sent_text.append(text)
                for frame in frames(account_id_header):
                    await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(frame)))

        return BridgeUpstream()

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", raw)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)


def _quota_refusal(reset_at: int) -> dict[str, JsonValue]:
    return {
        "type": "error",
        "status": 429,
        "error": {
            "code": "usage_limit_reached",
            "type": "usage_limit_reached",
            "message": "The usage limit has been reached",
            "resets_at": reset_at,
        },
    }


def _completion(account_name: str) -> list[dict[str, JsonValue]]:
    response = {"id": f"resp_{account_name}", "object": "response"}
    return [
        {"type": "response.created", "response": {**response, "status": "in_progress"}},
        {
            "type": "response.completed",
            "response": {
                **response,
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 24, "output_tokens": 2, "total_tokens": 26},
            },
        },
    ]


def _assert_no_pool_hint(response: Response) -> None:
    assert "retry-after" not in response.headers
    assert not any(header.startswith("x-codex-") for header in response.headers)


def _assert_no_replacement_after_first_frame_refusal(
    response: Response, *, bridge_enabled: bool, rejected_reset_at: int
) -> None:
    # These transport-specific outcomes predate the reset calculation change.
    if bridge_enabled:
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "no_accounts"
    else:
        assert response.status_code == 200, response.text
        assert "response.failed" in response.text and "usage_limit_reached" in response.text
    assert "resets_at" not in response.text
    assert int(response.headers.get("retry-after", "0")) <= 3
    for window in ("primary", "secondary", "monthly"):
        assert float(response.headers.get(f"x-codex-{window}-used-percent", "0")) < 100.0
        assert response.headers.get(f"x-codex-{window}-reset-at") != str(rejected_reset_at)


@pytest.mark.parametrize("bridge_enabled", [False, True], ids=["raw", "bridge"])
@pytest.mark.parametrize("case", ["only-unknown", "known-peer", "only-secondary", "primary-has-headroom"])
async def test_pool_reset_needs_every_blocking_window_on_the_returning_account(
    async_client, monkeypatch, bridge_enabled, case
):
    _install_bridge_settings(monkeypatch, enabled=bridge_enabled)
    first = await _import_account(async_client, "quota-first", "quota-first@example.com")
    second = await _import_account(async_client, "quota-second", "quota-second@example.com")
    now = int(time.time())
    known_return = now + 1200
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        if case in {"only-unknown", "known-peer"}:
            await usage.add_entry(first, 100, window="primary", window_minutes=300, reset_at=now + 600)
            await usage.add_entry(first, 100, window="secondary", window_minutes=10080, reset_at=None)
        else:
            if case == "primary-has-headroom":
                await usage.add_entry(first, 25, window="primary", window_minutes=300, reset_at=now + 1500)
            await usage.add_entry(first, 100, window="secondary", window_minutes=10080, reset_at=known_return)
        await usage.add_entry(second, 100, window="primary", window_minutes=300, reset_at=now + 900)
        await usage.add_entry(second, 100, window="secondary", window_minutes=10080, reset_at=known_return)
        first_account, second_account = await session.get(Account, first), await session.get(Account, second)
        assert first_account is not None and second_account is not None
        first_account.status = AccountStatus.QUOTA_EXCEEDED
        second_account.status = AccountStatus.QUOTA_EXCEEDED
        second_account.reset_at = known_return
        await session.commit()

    _, auth = await _scoped_key(async_client, *((first, second) if case == "known-peer" else (first,)))

    async def unexpected_dispatch(*args, **kwargs):
        pytest.fail("a quota-blocked account must not receive a request")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", unexpected_dispatch)
    monkeypatch.setattr(proxy_module, "core_stream_responses", unexpected_dispatch)

    response = await async_client.post("/v1/responses", headers=auth, json=_RESPONSES)
    assert response.status_code == 429, response.text
    error = response.json()["error"]
    assert error["code"] == "usage_limit_reached"
    if case != "only-unknown":
        assert error["resets_at"] == known_return
        assert response.headers["x-codex-secondary-used-percent"] == "100.0"
        assert response.headers["x-codex-secondary-reset-at"] == str(known_return)
        assert response.headers["x-codex-secondary-window-minutes"] == "10080"
        assert 0 < int(response.headers["retry-after"]) <= 1200
    else:
        assert "resets_at" not in error
        assert "retry-after" not in response.headers
        assert not any(
            response.headers.get(f"x-codex-{window}-used-percent") == "100.0" for window in ("primary", "secondary")
        )


@pytest.mark.parametrize("bridge_enabled", [False, True], ids=["raw", "bridge"])
@pytest.mark.parametrize("primary_blocked", [False, True], ids=["historical-only", "confirmed-primary"])
async def test_historical_secondary_pressure_does_not_supply_a_pool_reset(
    async_client, monkeypatch, bridge_enabled, primary_blocked
):
    _install_bridge_settings(monkeypatch, enabled=bridge_enabled)
    account_id = await _import_account(async_client, "stale", "stale@example.com")
    _, auth = await _scoped_key(async_client, account_id)
    now = int(time.time())
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(
            account_id,
            100,
            window="secondary",
            window_minutes=10080,
            reset_at=now + 1200,
            recorded_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        if primary_blocked:
            await usage.add_entry(account_id, 100, window="primary", window_minutes=300, reset_at=now + 600)
        account = await session.get(Account, account_id)
        assert account is not None
        account.status = AccountStatus.QUOTA_EXCEEDED
        account.blocked_at = now
        account.reset_at = now + 1800
        await session.commit()

    async def unexpected_dispatch(*args, **kwargs):
        pytest.fail("a blocked account must not receive a request")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", unexpected_dispatch)
    monkeypatch.setattr(proxy_module, "core_stream_responses", unexpected_dispatch)
    response = await async_client.post("/v1/responses", headers=auth, json=_RESPONSES)
    if not primary_blocked and not bridge_enabled:
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events[-1]["type"] == "response.failed"
        error = events[-1]["response"]["error"]
    else:
        assert response.status_code == (429 if primary_blocked else 503), response.text
        error = response.json()["error"]
    assert error["code"] == ("usage_limit_reached" if primary_blocked else "no_accounts")
    assert "resets_at" not in error
    assert not any(
        response.headers.get(f"x-codex-{window}-used-percent") == "100.0" for window in ("primary", "secondary")
    )
    assert int(response.headers.get("retry-after", "0")) <= 3


@pytest.mark.parametrize("bridge_enabled", [False, True], ids=["raw", "bridge"])
@pytest.mark.parametrize("allow_peer", [False, True], ids=["forbidden-peer", "same-pool-peer"])
async def test_admission_refusal_can_retry_only_an_assigned_account(
    async_client, monkeypatch, bridge_enabled, allow_peer
):
    _install_bridge_settings(monkeypatch, enabled=bridge_enabled)
    first = await _import_account(async_client, "first", "first@example.com")
    second = await _import_account(async_client, "second", "second@example.com")
    async with SessionLocal() as session:
        # Prefer the first account under the real usage-weighted selector.
        usage = UsageRepository(session)
        ends = int(time.time()) + 3600
        await usage.add_entry(first, 5, window="primary", window_minutes=300, reset_at=ends)
        await usage.add_entry(second, 25, window="primary", window_minutes=300, reset_at=ends)
    key_id, auth = await _scoped_key(async_client, *((first, second) if allow_peer else (first,)))
    reset_at = int(time.time()) + 1200
    attempts = []

    def frames(account):
        attempts.append(account)
        return [_quota_refusal(reset_at)] if account == "first" else _completion(account)

    _install_native_upstreams(monkeypatch, frames)

    response = await async_client.post("/v1/responses", headers=auth, json=_RESPONSES)
    if allow_peer:
        assert response.status_code == 200, response.text
        assert "resp_second" in response.text and "response.completed" in response.text
        assert attempts == ["first", "second"]
        assert "retry-after" not in response.headers
        assert await _key_usage(key_id) == (26, ["finalized"])
    else:
        assert attempts == ["first"]
        _assert_no_replacement_after_first_frame_refusal(
            response, bridge_enabled=bridge_enabled, rejected_reset_at=reset_at
        )
        assert await _key_usage(key_id) == (0, ["released"])


@pytest.mark.parametrize("bridge_enabled", [False, True], ids=["raw", "bridge"])
async def test_native_recovery_does_not_clear_other_pools_or_charge_failed_attempt(
    async_client,
    monkeypatch,
    fake_cliproxy,  # noqa: F811
    openrouter_enabled,  # noqa: F811
    fake_openrouter,  # noqa: F811
    _fresh_cliproxy_route_memory,  # noqa: F811
    bridge_enabled,
):
    _install_bridge_settings(monkeypatch, enabled=bridge_enabled)
    first = await _import_account(async_client, "returning", "returning@example.com")
    key_id, auth = await _scoped_key(async_client, first)
    _, claude_auth = await _scoped_key(async_client, name="claude")
    _, xai_auth = await _scoped_key(async_client, name="xai")
    _, external_auth = await _scoped_key(async_client, name="external")
    pool_deadline = int(time.time()) + 120
    claude_reset = datetime.now(timezone.utc) + timedelta(hours=3)
    await _store_quota_snapshot((_enabled_auth("a.json", "acct-a"),))
    async with SessionLocal() as session:
        await UsageRepository(session).add_entry(
            first, 100, window="primary", window_minutes=300, reset_at=pool_deadline
        )
    attempts = []

    def frames(account):
        attempts.append(account)
        if time.time() < pool_deadline:
            return [_quota_refusal(pool_deadline)]
        return _completion(account)

    _install_native_upstreams(monkeypatch, frames)

    rejected = await async_client.post("/v1/responses", headers=auth, json=_RESPONSES)
    _assert_no_replacement_after_first_frame_refusal(
        rejected, bridge_enabled=bridge_enabled, rejected_reset_at=pool_deadline
    )
    assert await _key_usage(key_id) == (0, ["released"])

    held, claude_healthy, xai, external = await asyncio.gather(
        async_client.post("/v1/responses", headers=auth, json=_RESPONSES),
        async_client.post("/v1/chat/completions", headers=claude_auth, json=_chat()),
        async_client.post("/v1/responses", headers=xai_auth, json=_xai_request()),
        async_client.post(
            "/v1/chat/completions",
            headers=external_auth,
            json={"model": "deepseek/deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
        ),
    )
    assert held.status_code == 429, held.text
    assert held.json()["error"]["code"] == "usage_limit_reached"
    assert held.json()["error"]["resets_at"] == pool_deadline
    assert held.headers["x-codex-primary-reset-at"] == str(pool_deadline)
    assert attempts == ["returning"]
    assert await _key_usage(key_id) == (0, ["released", "released"])
    assert claude_healthy.status_code == 200, claude_healthy.text
    _assert_no_pool_hint(claude_healthy)
    assert [payload["model"] for payload in fake_cliproxy.chat_payloads] == [f"acct-a/{_chat()['model']}"]

    await _hold_every_auth_until(claude_reset)
    # Advance wall time and simulate the next usage sample. Leave the account
    # status and cooldown in place and keep request timers monotonic.
    monkeypatch.setattr(time, "time", lambda: pool_deadline + 1)
    async with SessionLocal() as session:
        await UsageRepository(session).add_entry(
            first, 4, window="primary", window_minutes=300, reset_at=pool_deadline + 18000
        )
    get_account_selection_cache().invalidate()
    await get_rate_limit_headers_cache().invalidate()
    recovered, claude = await asyncio.gather(
        async_client.post("/v1/responses", headers=auth, json=_RESPONSES),
        async_client.post("/v1/chat/completions", headers=claude_auth, json=_chat()),
    )
    assert recovered.status_code == 200, recovered.text
    assert "resp_returning" in recovered.text and "response.completed" in recovered.text
    assert "retry-after" not in recovered.headers
    assert recovered.headers.get("x-codex-primary-reset-at") != str(pool_deadline)
    assert recovered.headers.get("x-codex-primary-used-percent") != "100.0"
    assert attempts == ["returning", "returning"]
    assert await _key_usage(key_id) == (26, ["finalized", "released", "released"])

    assert claude.status_code == 429, claude.text
    assert claude.json()["error"]["code"] == "rate_limit_exceeded"
    assert claude.json()["error"]["resets_at"] == int(claude_reset.timestamp())
    assert int(claude.headers["retry-after"]) > 7200
    assert not any(header.startswith("x-codex-") for header in claude.headers)
    assert len(fake_cliproxy.chat_payloads) == 1
    assert xai.status_code == 200, xai.text
    assert len(fake_cliproxy.responses_payloads) == 1
    _assert_no_pool_hint(xai)
    assert external.status_code == 200, external.text
    assert len(fake_openrouter.chat_payloads) == 1
    _assert_no_pool_hint(external)


@pytest.mark.parametrize("emit_tool", [False, True], ids=["first-frame", "after-tool"])
async def test_image_bypass_does_not_retry_an_incomplete_stream(async_client, monkeypatch, emit_tool):
    _install_bridge_settings(monkeypatch, enabled=True)
    first = await _import_account(async_client, "first", "first-eof@example.com")
    second = await _import_account(async_client, "second", "second-eof@example.com")
    _, auth = await _scoped_key(async_client, first, second)
    accounts = []

    def frames(account):
        accounts.append(account)
        response_id = f"resp_{account}"
        started = [
            _completion(account)[0],
            {
                "type": "response.output_item.added",
                "response_id": response_id,
                "output_index": 0,
                "item": {
                    "id": "fc_fixture",
                    "type": "function_call",
                    "status": "in_progress",
                    "name": "example_tool",
                    "call_id": "call_fixture",
                    "arguments": "",
                },
            },
        ]
        failed = {
            "type": "response.failed",
            "response": {
                "id": response_id,
                "object": "response",
                "status": "failed",
                "error": {"code": "stream_incomplete", "message": "Upstream closed stream without completion"},
            },
        }
        # After progress, end the iterator without a terminal frame. For the
        # first-frame case, simulate the core client's synthetic EOF event.
        return started if emit_tool else [failed]

    _install_native_upstreams(monkeypatch, frames)

    async def unexpected_bridge(*args, **kwargs):
        pytest.fail("image input must use the raw route even when the bridge is enabled")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", unexpected_bridge)
    response = await async_client.post(
        "/v1/responses",
        headers=auth,
        json={
            **_RESPONSES,
            "input": [
                {"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,AA=="}]}
            ],
        },
    )
    assert len(accounts) == 1
    assert "retry-after" not in response.headers
    assert not any(
        name.endswith("-used-percent") and float(value) >= 100.0
        for name, value in response.headers.items()
        if name.startswith("x-codex-")
    )
    assert "resets_at" not in response.text
    if emit_tool:
        assert response.status_code == 200, response.text
        assert "call_fixture" in response.text
        final_event = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
        assert final_event["type"] == "response.failed"
        assert final_event["response"]["error"]["code"] == "upstream_stream_truncated"
    else:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "stream_incomplete"
