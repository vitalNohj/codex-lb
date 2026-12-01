from __future__ import annotations

import asyncio
import base64
import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

import app.modules.proxy.service as proxy_service
from app.core.clients.proxy import CODEX_ALPHA_SEARCH_REQUEST_KIND, CodexControlResponse, ProxyResponseError
from app.core.config.settings import get_settings
from app.core.errors import openai_error
from app.db.models import RequestLog
from app.db.session import SessionLocal

pytestmark = pytest.mark.integration


async def _import_account(client: AsyncClient, account: str) -> str:
    claims = {
        "email": f"{account}@example.org",
        "chatgpt_account_id": account,
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
    }
    token = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    auth = {"tokens": {"idToken": f"header.{token}.sig", "accessToken": "test-token", "refreshToken": "test-refresh"}}
    response = await client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
    )
    assert response.status_code == 200, response.text
    return response.json()["accountId"]


async def _create_key(client: AsyncClient, name: str = "search-key", **fields: object) -> tuple[dict[str, str], str]:
    response = await client.post("/api/api-keys/", json={"name": name, **fields})
    assert response.status_code == 200, response.text
    return {"authorization": f"Bearer {response.json()['key']}"}, response.json()["id"]


async def _search_logs() -> list[RequestLog]:
    async with SessionLocal() as session:
        return list(
            (
                await session.scalars(
                    select(RequestLog)
                    .where(RequestLog.request_kind == CODEX_ALPHA_SEARCH_REQUEST_KIND)
                    .order_by(RequestLog.id)
                )
            ).all()
        )


def _upstream(body: bytes = b'{"results": []}') -> CodexControlResponse:
    return CodexControlResponse(status_code=200, body=body, headers={"content-type": "application/json"})


@pytest.mark.asyncio
async def test_search_requires_valid_key_even_when_normal_proxy_auth_is_off(async_client: AsyncClient) -> None:
    settings = await async_client.get("/api/settings")
    assert settings.status_code == 200
    assert settings.json()["apiKeyAuthEnabled"] is False
    for auth in (None, "Basic dGVzdA==", "Bearer not-a-valid-key"):
        headers = {"authorization": auth} if auth else {}
        response = await async_client.post("/v1/search", json={"query": "test search"}, headers=headers)
        assert response.status_code == 401
        assert response.json()["error"]["type"] == "authentication_error"
        assert response.json()["error"]["code"] == "invalid_api_key"
    logs = await _search_logs()
    assert len(logs) == 3
    assert all(log.status == "error" and log.api_key_id is None and log.account_id is None for log in logs)


@pytest.mark.asyncio
async def test_search_forwards_normalized_command_and_logs_success(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = await _import_account(async_client, "search-account")
    headers, key_id = await _create_key(async_client)

    async def fake_upstream(path, *, method, payload, query_params, headers, access_token, account_id, **_kwargs):
        assert (path, method, account_id, access_token) == ("alpha/search", "POST", "search-account", "test-token")
        assert not query_params
        assert not ({"session_id", "chatgpt-account-id", "cookie", "authorization"} & headers.keys())
        body = json.loads(payload)
        assert body["commands"] == {
            "search_query": [{"q": "fresh docs", "recency": 3, "domains": ["example.org"]}],
            "response_length": "short",
        }
        return _upstream(
            b'{"results":[{"title":"One","url":"https://example.org/1","snippet":"Text"},{"url":"https://example.org/2"}]}'
        )

    monkeypatch.setattr(proxy_service, "core_codex_control_request", fake_upstream)
    response = await async_client.post(
        "/v1/search?another=parameter",
        headers={**headers, "session_id": "not-forwarded", "chatgpt-account-id": "not-forwarded", "cookie": "x=1"},
        json={"query": "fresh docs", "max_results": 1, "recency_days": 3, "domains": ["example.org"]},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["results"] == [{"title": "One", "url": "https://example.org/1", "snippet": "Text"}]
    (log,) = await _search_logs()
    assert (log.status, log.api_key_id, log.account_id) == ("success", key_id, account_id)
    assert log.request_id == result["request_id"]
    assert log.latency_ms is not None and log.latency_ms >= 0


@pytest.mark.asyncio
async def test_search_rate_limit_is_per_key_and_keeps_429(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "proxy_search_requests_per_minute", 1)
    await _import_account(async_client, "search-rate")
    headers, key_id = await _create_key(async_client, rateLimitAsPaymentRequired=True)
    other_headers, _ = await _create_key(async_client, "other-key")
    calls = 0

    async def fake_upstream(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return _upstream()

    monkeypatch.setattr(proxy_service, "core_codex_control_request", fake_upstream)
    assert (await async_client.post("/v1/search", json={"query": "one"}, headers=headers)).status_code == 200
    response = await async_client.post("/v1/search", json={"query": "two"}, headers=headers)
    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert response.json()["error"]["code"] == "search_rate_limit_exceeded"
    assert (await async_client.post("/v1/search", json={"query": "three"}, headers=other_headers)).status_code == 200
    assert calls == 2
    (log,) = [row for row in await _search_logs() if row.status == "error"]
    assert (log.api_key_id, log.account_id, log.error_code) == (key_id, None, "search_rate_limit_exceeded")


@pytest.mark.asyncio
async def test_search_concurrency_limit_releases_slot(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "proxy_search_max_concurrent", 1)
    await _import_account(async_client, "search-concurrency")
    headers, _ = await _create_key(async_client)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_upstream(*_args, **_kwargs):
        started.set()
        await release.wait()
        return _upstream()

    monkeypatch.setattr(proxy_service, "core_codex_control_request", fake_upstream)
    async with asyncio.TaskGroup() as group:
        active = group.create_task(async_client.post("/v1/search", json={"query": "one"}, headers=headers))
        await asyncio.wait_for(started.wait(), timeout=5)
        try:
            refused = await async_client.post("/v1/search", json={"query": "two"}, headers=headers)
            assert refused.status_code == 429
            assert refused.headers["retry-after"] == "1"
            assert refused.json()["error"]["code"] == "search_concurrency_limit_exceeded"
        finally:
            release.set()
    assert active.result().status_code == 200
    assert (await async_client.post("/v1/search", json={"query": "three"}, headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_search_uses_refresh_and_account_failover(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = {name: await _import_account(async_client, name) for name in ("search-failover-a", "search-failover-b")}
    headers, key_id = await _create_key(async_client)
    attempts: list[str] = []
    refreshed: list[str] = []

    async def ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        if force:
            refreshed.append(account.chatgpt_account_id)
        return account

    async def fake_upstream(*_args, account_id, **_kwargs):
        attempts.append(account_id)
        if account_id == attempts[0]:
            raise ProxyResponseError(401, openai_error("invalid_api_key", "Upstream sign-in expired"))
        return _upstream()

    monkeypatch.setattr(proxy_service, "core_codex_control_request", fake_upstream)
    monkeypatch.setattr(proxy_service.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    response = await async_client.post("/v1/search", json={"query": "failover"}, headers=headers)
    assert response.status_code == 200, response.text
    assert len(attempts) == 3
    assert attempts[:2] == [attempts[0]] * 2
    assert attempts[0] != attempts[2]
    assert refreshed == [attempts[0]]
    (log,) = await _search_logs()
    assert (log.status, log.api_key_id, log.account_id) == ("success", key_id, accounts[attempts[2]])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_status", "status", "code"),
    [
        (504, 504, "upstream_request_timeout"),
        (503, 503, "upstream_unavailable"),
        (200, 503, "upstream_unavailable"),  # Malformed success response is not logged as a success.
        (429, 429, "rate_limit_exceeded"),
    ],
)
async def test_search_returns_typed_errors_without_query_text(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_status: int,
    status: int,
    code: str,
) -> None:
    account_id = await _import_account(async_client, "search-error")
    headers, key_id = await _create_key(async_client)
    query = "query privacy marker"

    async def fake_upstream(*_args, **_kwargs):
        if failure_status == 200:
            return _upstream(b'{"invalid":"query privacy marker"}')
        raise ProxyResponseError(
            failure_status,
            openai_error("upstream_error", f"Upstream echoed {query}"),
            failure_detail=query,
            retry_after_seconds=7 if failure_status == 429 else None,
        )

    monkeypatch.setattr(proxy_service, "core_codex_control_request", fake_upstream)
    response = await async_client.post("/v1/search", headers=headers, json={"query": query})
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    if status == 429:
        assert response.headers["retry-after"] == "7"
    assert query not in response.text
    assert query not in caplog.text
    (log,) = await _search_logs()
    assert (log.status, log.error_code, log.api_key_id, log.account_id) == ("error", code, key_id, account_id)
    assert log.error_message is None
    assert log.failure_detail is None


@pytest.mark.asyncio
async def test_search_invalid_payload_does_not_log_query(
    async_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    headers, key_id = await _create_key(async_client)
    query = "invalid payload privacy marker"
    response = await async_client.post("/v1/search", json={"query": query, "max_results": 999}, headers=headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"
    assert query not in response.text
    assert query not in caplog.text
    (log,) = await _search_logs()
    assert (log.status, log.api_key_id, log.account_id) == ("error", key_id, None)
