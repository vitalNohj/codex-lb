"""A shared API key lists only the models the owner set up on purpose.

CLIProxyAPI's discovered catalog can hold dozens of models nobody chose to
offer. A shared key (handed to a friend or client) is shown only pinned full
models, the strip-prefix ids that name them, and configured aliases. The key's
allowed models narrow that further. A key that is not shared, and the
dashboard, still see the discovered models. Listing is the only change: a
shared key that names a discovered model is still routed to it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import app.core.usage.external_pricing.service as external_pricing_service
from app.core.clients.claude_sidecar import ClaudeSidecarClient, SidecarModel
from app.core.usage.external_pricing.store import ExternalModelPriceStore
from app.core.usage.pricing import ModelPrice
from app.db.session import SessionLocal

pytestmark = pytest.mark.integration

_PINNED = "claude-pinned-9"
_OTHER_PINNED = "claude-other-pinned-9"
_DISCOVERED = "claude-discovered-9"
_ALIAS = "team/claude"
_LISTED_IDS = (
    _PINNED,
    _OTHER_PINNED,
    _DISCOVERED,
    f"cc/{_PINNED}",
    f"cc/{_OTHER_PINNED}",
    f"cc/{_DISCOVERED}",
)


@pytest.fixture(autouse=True)
def _no_background_price_lookups(monkeypatch):
    """A listing schedules lookups for unpriced ids; keep them offline."""

    async def submit(key, factory):
        del key, factory

    monkeypatch.setattr(external_pricing_service._coordinator, "submit", submit)


@pytest.fixture
async def claude_catalog(async_client, monkeypatch):
    """Two pinned Claude models, one discovered-only model, and an alias, all priced."""

    monkeypatch.setattr(
        ClaudeSidecarClient,
        "list_models_cached",
        AsyncMock(
            return_value=[
                SidecarModel(id=_PINNED, owned_by="anthropic"),
                SidecarModel(id=_OTHER_PINNED, owned_by="anthropic"),
                SidecarModel(id=_DISCOVERED, owned_by="anthropic"),
            ]
        ),
    )
    response = await async_client.put(
        "/api/settings",
        json={
            "apiKeyAuthEnabled": True,
            "claudeSidecarEnabled": True,
            "claudeSidecarBaseUrl": "http://127.0.0.1:9",
            "claudeSidecarApiKey": "synthetic-key",
            "claudeSidecarModelPrefixes": [
                {"prefix": "claude", "strip": False},
                {"prefix": "cc/", "strip": True},
            ],
            "claudeSidecarFullModels": [_PINNED, _OTHER_PINNED],
            "modelAliases": {_ALIAS: {"targets": [_PINNED]}},
        },
    )
    assert response.status_code == 200, response.text
    # Every id is priced, so the shared-key price filter keeps them all and
    # only the set-up rule can hide one.
    async with SessionLocal() as session:
        for model in _LISTED_IDS:
            await ExternalModelPriceStore(session).record_resolved(
                provider="cliproxy",
                incoming_model=model,
                catalog_model=model,
                catalog_source="cliproxy",
                price=ModelPrice(input_per_1m=1.0, output_per_1m=5.0),
                resolution_step="exact",
            )
    return async_client


async def _create_key(async_client, *, name: str, shared: bool, **extra: object) -> str:
    response = await async_client.post("/api/api-keys/", json={"name": name, "isShared": shared, **extra})
    assert response.status_code == 200, response.text
    return response.json()["key"]


async def _listed_ids(async_client, key: str) -> tuple[set[str], set[str], set[str]]:
    """IDs from ``/v1/models``, its Codex-client shape, and ``/backend-api/codex/models``."""

    headers = {"Authorization": f"Bearer {key}"}
    v1 = await async_client.get("/v1/models", headers=headers)
    assert v1.status_code == 200, v1.text
    codex_ids: list[set[str]] = []
    for path in ("/v1/models?client_version=0.114.0", "/backend-api/codex/models"):
        codex = await async_client.get(path, headers=headers)
        assert codex.status_code == 200, codex.text
        body = codex.json()
        codex_ids.append({entry["slug"] for entry in body["models"]} | {item["id"] for item in body["data"]})
    return {item["id"] for item in v1.json()["data"]}, codex_ids[0], codex_ids[1]


@pytest.mark.asyncio
async def test_a_shared_key_does_not_list_a_discovered_only_claude_model(claude_catalog):
    key = await _create_key(claude_catalog, name="shared-listing", shared=True)

    v1_ids, codex_client_ids, codex_ids = await _listed_ids(claude_catalog, key)

    assert _DISCOVERED not in v1_ids
    assert f"cc/{_DISCOVERED}" not in v1_ids
    assert _DISCOVERED not in codex_client_ids | codex_ids
    assert f"cc/{_DISCOVERED}" not in codex_client_ids | codex_ids


@pytest.mark.asyncio
async def test_a_shared_key_still_lists_pinned_models_and_configured_aliases(claude_catalog):
    key = await _create_key(claude_catalog, name="shared-pinned", shared=True)

    v1_ids, _, _ = await _listed_ids(claude_catalog, key)

    assert {_PINNED, _OTHER_PINNED, f"cc/{_PINNED}", f"cc/{_OTHER_PINNED}", _ALIAS} <= v1_ids


@pytest.mark.asyncio
async def test_a_key_that_is_not_shared_and_the_dashboard_still_list_discovered_models(claude_catalog):
    key = await _create_key(claude_catalog, name="private-listing", shared=False)

    private_ids, _, _ = await _listed_ids(claude_catalog, key)

    expected = {_DISCOVERED, f"cc/{_DISCOVERED}", _PINNED, f"cc/{_PINNED}", _ALIAS}
    assert expected <= private_ids
    # The dashboard picker lists the discovered model too.
    dashboard = await claude_catalog.get("/api/models")
    assert dashboard.status_code == 200, dashboard.text
    assert _DISCOVERED in dashboard.text


@pytest.mark.asyncio
async def test_a_shared_keys_allowed_models_narrow_the_list_further(claude_catalog):
    key = await _create_key(
        claude_catalog,
        name="shared-allowed",
        shared=True,
        allowedModels=[_PINNED, _DISCOVERED],
    )

    v1_ids, _, _ = await _listed_ids(claude_catalog, key)

    assert _PINNED in v1_ids
    assert _ALIAS in v1_ids
    # Not allowed, though set up.
    assert _OTHER_PINNED not in v1_ids
    assert f"cc/{_OTHER_PINNED}" not in v1_ids
    # Allowed, though only discovered: still not listed.
    assert _DISCOVERED not in v1_ids
    assert f"cc/{_DISCOVERED}" not in v1_ids


@pytest.mark.asyncio
async def test_a_shared_key_that_names_a_discovered_model_is_still_routed_to_it(claude_catalog, monkeypatch):
    sent: list[dict] = []

    async def chat_completion(self, payload):
        del self
        sent.append(dict(payload))
        return {
            "id": "chatcmpl-sidecar",
            "object": "chat.completion",
            "model": payload["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    async def no_credential_route(body, **_kwargs):
        del body
        return None

    monkeypatch.setattr(ClaudeSidecarClient, "chat_completion", chat_completion)
    monkeypatch.setattr(
        "app.modules.proxy.claude_sidecar_dispatch.apply_cliproxy_account_route",
        no_credential_route,
    )
    key = await _create_key(claude_catalog, name="shared-routing", shared=True)

    v1_ids, _, _ = await _listed_ids(claude_catalog, key)
    assert _DISCOVERED not in v1_ids

    response = await claude_catalog.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _DISCOVERED, "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "hi"
    assert [payload["model"] for payload in sent] == [_DISCOVERED]
