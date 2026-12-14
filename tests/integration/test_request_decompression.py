from __future__ import annotations

import gzip
import json
from collections.abc import AsyncIterator

import pytest
import zstandard as zstd
from httpx import ASGITransport, AsyncByteStream, AsyncClient

import app.core.middleware.request_body_limit as request_body_limit_module
from app.core.ingress_limits import MAX_DECOMPRESSED_BODY_BYTES, MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES

pytestmark = pytest.mark.integration


class _ChunkedBody(AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_zstd_request_decompression(async_client, monkeypatch):
    payload = {
        "stickyThreadsEnabled": True,
        "preferEarlierResetAccounts": False,
    }
    body = json.dumps(payload).encode("utf-8")

    compressed = zstd.ZstdCompressor().compress(body)
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", max(len(body), len(compressed)) + 8)

    response = await async_client.put(
        "/api/settings",
        content=compressed,
        headers={"Content-Encoding": "zstd", "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["stickyThreadsEnabled"] is True
    assert data["preferEarlierResetAccounts"] is False


@pytest.mark.asyncio
async def test_zstd_request_decompression_rejects_large_payload(async_client, monkeypatch):
    payload = {
        "stickyThreadsEnabled": True,
        "preferEarlierResetAccounts": False,
        "padding": "A" * 512,
    }
    body = json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 128)

    compressed = zstd.ZstdCompressor().compress(body)
    response = await async_client.put(
        "/api/settings",
        content=compressed,
        headers={"Content-Encoding": "zstd", "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    payload = response.json()
    assert payload["error"]["code"] == "payload_too_large"


@pytest.mark.asyncio
async def test_uncompressed_chunked_typed_body_is_bounded(async_client, monkeypatch):
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 128)
    body = json.dumps(
        {
            "stickyThreadsEnabled": True,
            "preferEarlierResetAccounts": False,
            "padding": "A" * 512,
        }
    ).encode("utf-8")

    response = await async_client.put(
        "/api/settings",
        content=_ChunkedBody(body[:64], body[64:]),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"] == {
        "code": "payload_too_large",
        "message": "Request body exceeds the maximum allowed size",
    }


@pytest.mark.asyncio
async def test_proxy_raw_overflow_uses_openai_envelope_before_auth(async_client, monkeypatch):
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 32)
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES", 32)

    response = await async_client.post(
        "/v1/chat/completions",
        content=b"x" * 33,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"] == {
        "message": "Request body exceeds the maximum allowed size",
        "type": "invalid_request_error",
        "code": "payload_too_large",
    }
    assert response.headers["x-app-version"]
    assert response.headers["x-request-id"]


@pytest.mark.asyncio
async def test_proxy_malformed_compression_uses_openai_envelope(async_client, monkeypatch):
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 128)

    response = await async_client.post(
        "/v1/chat/completions",
        content=b"not-zstd",
        headers={"Content-Encoding": "zstd", "Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error"] == {
        "message": "Request body is compressed but could not be decompressed",
        "type": "invalid_request_error",
        "code": "invalid_request_error",
    }


@pytest.mark.asyncio
async def test_trailing_slash_responses_route_bounds_chunked_body_without_redirect(async_client, monkeypatch):
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 8)
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES", 32)

    response = await async_client.post(
        "/v1/responses/",
        content=_ChunkedBody(b"x" * 16, b"x" * 17),
        headers={"Content-Type": "application/json"},
        follow_redirects=False,
    )

    assert response.status_code == 413
    assert response.headers.get("location") is None
    assert response.json()["error"]["code"] == "payload_too_large"


@pytest.mark.asyncio
async def test_aliased_responses_budget_preserves_real_proxy_authorization(app_instance, monkeypatch):
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_BODY_BYTES", 8)
    monkeypatch.setattr(request_body_limit_module, "MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES", 256)
    body = json.dumps(
        {
            "model": "gpt-5.1",
            "input": "valid body that is larger than the general ingress budget",
        }
    ).encode("utf-8")
    assert 8 < len(body) <= 256

    async with app_instance.router.lifespan_context(app_instance):
        transport = ASGITransport(app=app_instance, client=("203.0.113.11", 50001))
        async with AsyncClient(transport=transport, base_url="http://lb.example") as remote_client:
            response = await remote_client.post(
                "/backend-api/codex/v1/responses/",
                content=_ChunkedBody(body[:16], body[16:]),
                headers={"Content-Type": "application/json"},
            )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


_MIB = 1024 * 1024


def _chat_completions_body(size: int) -> bytes:
    """A whole-history chat turn padded with one inline image to exactly ``size`` bytes."""

    prefix = (
        b'{"model":"gpt-5.1","messages":[{"role":"user","content":[{"type":"image_url",'
        b'"image_url":{"url":"data:image/png;base64,'
    )
    suffix = b'"}}]}]}'
    padding = size - len(prefix) - len(suffix)
    assert padding > 0
    return prefix + b"A" * padding + suffix


async def _post_as_remote_client(app_instance, path: str, *, content, headers: dict[str, str]):
    """Post from a non-loopback client so proxy authorization runs after the body is read."""

    async with app_instance.router.lifespan_context(app_instance):
        transport = ASGITransport(app=app_instance, client=("203.0.113.11", 50001))
        async with AsyncClient(transport=transport, base_url="http://lb.example") as remote_client:
            return await remote_client.post(path, content=content, headers=headers)


def _assert_payload_too_large(response) -> None:
    assert response.status_code == 413
    assert response.json()["error"] == {
        "message": "Request body exceeds the maximum allowed size",
        "type": "invalid_request_error",
        "code": "payload_too_large",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/chat/completions/"])
@pytest.mark.parametrize("encoding", [None, "gzip"])
async def test_chat_completions_admits_whole_conversation_body_above_general_budget(
    app_instance,
    path: str,
    encoding: str | None,
):
    body = _chat_completions_body(40 * _MIB)
    assert MAX_DECOMPRESSED_BODY_BYTES < len(body) < MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES
    headers = {"Content-Type": "application/json"}
    content = body
    if encoding == "gzip":
        content = gzip.compress(body, compresslevel=1)
        headers["Content-Encoding"] = "gzip"

    response = await _post_as_remote_client(app_instance, path, content=content, headers=headers)

    # The body cleared both ingress guards and FastAPI parsed it; the request
    # then stops at proxy authorization instead of the 413 limit guard.
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.asyncio
async def test_chat_completions_rejects_declared_body_above_whole_conversation_budget(app_instance):
    body = _chat_completions_body(MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES + 1)

    response = await _post_as_remote_client(
        app_instance,
        "/v1/chat/completions",
        content=body,
        headers={"Content-Type": "application/json"},
    )

    _assert_payload_too_large(response)


@pytest.mark.asyncio
async def test_chat_completions_rejects_chunked_body_above_whole_conversation_budget(app_instance):
    chunk = b"A" * (8 * _MIB)
    chunks = [chunk] * (MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES // len(chunk)) + [b"A"]

    response = await _post_as_remote_client(
        app_instance,
        "/v1/chat/completions",
        content=_ChunkedBody(*chunks),
        headers={"Content-Type": "application/json"},
    )

    _assert_payload_too_large(response)


@pytest.mark.asyncio
async def test_chat_completions_rejects_gzip_body_expanding_above_whole_conversation_budget(app_instance):
    body = _chat_completions_body(MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES + 1)
    compressed = gzip.compress(body, compresslevel=1)
    assert len(compressed) < MAX_DECOMPRESSED_BODY_BYTES

    response = await _post_as_remote_client(
        app_instance,
        "/v1/chat/completions",
        content=compressed,
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )

    _assert_payload_too_large(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/embeddings", "/v1/responses/compact", "/v1/images/generations"])
@pytest.mark.parametrize("encoding", [None, "gzip"])
async def test_other_paths_keep_general_budget(app_instance, path: str, encoding: str | None):
    body = _chat_completions_body(MAX_DECOMPRESSED_BODY_BYTES + 1)
    headers = {"Content-Type": "application/json"}
    content = body
    if encoding == "gzip":
        content = gzip.compress(body, compresslevel=1)
        headers["Content-Encoding"] = "gzip"

    response = await _post_as_remote_client(app_instance, path, content=content, headers=headers)

    _assert_payload_too_large(response)
