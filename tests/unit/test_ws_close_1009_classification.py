"""Upstream websocket close-1009 classification (allow-bounded-inline-images-on-bridge).

Close code 1009 (message too big) is terminal payload evidence, not transport
evidence: the classifier must be close-code-exact (1006/None and 1000 keep
their existing semantics), and the terminal message must read as a payload
rejection rather than a generic disconnect.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import aiohttp
import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_MESSAGE_TOO_BIG_CLOSE_CODE,
    UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
    CodexUpstreamWebSocket,
    UpstreamWebSocketMessage,
    UpstreamWebSocketTransportError,
    WebsocketsUpstreamWebSocket,
    is_upstream_message_too_big_close_code,
)
from app.modules.proxy._service.streaming.helpers import (
    _classify_upstream_close,
    _is_upstream_payload_too_large_close,
)
from app.modules.proxy._service.websocket.helpers import (
    _upstream_websocket_disconnect_message,
    _upstream_websocket_payload_too_large_message,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("close_code", "expected"),
    [
        pytest.param(1009, True, id="message_too_big"),
        pytest.param(None, False, id="no_close_frame"),
        pytest.param(1006, False, id="abnormal_closure_synth"),
        pytest.param(1000, False, id="clean"),
        pytest.param(1011, False, id="server_error"),
        pytest.param(1008, False, id="policy_violation"),
    ],
)
def test_close_code_predicate_is_exact(close_code: int | None, expected: bool) -> None:
    assert is_upstream_message_too_big_close_code(close_code) is expected
    assert _is_upstream_payload_too_large_close(close_code) is expected


def test_close_code_constant_is_rfc_6455_message_too_big() -> None:
    assert UPSTREAM_WEBSOCKET_MESSAGE_TOO_BIG_CLOSE_CODE == 1009


@pytest.mark.parametrize(
    ("close_code", "events", "expected"),
    [
        pytest.param(1009, 0, "payload_too_large", id="too_big_before_events"),
        pytest.param(1009, 5, "payload_too_large", id="too_big_after_events"),
        pytest.param(1000, 0, "clean", id="clean_before_events_unchanged"),
        pytest.param(1000, 3, "transient", id="clean_after_events_unchanged"),
        pytest.param(1006, 0, "transient", id="generic_disconnect_unchanged"),
        pytest.param(None, 0, "transient", id="no_close_frame_unchanged"),
    ],
)
def test_classify_upstream_close(close_code: int | None, events: int, expected: str) -> None:
    assert _classify_upstream_close(close_code, response_events_seen=events) == expected


def test_payload_too_large_message_is_distinct_from_generic_disconnect() -> None:
    close_message = _upstream_websocket_disconnect_message(
        UpstreamWebSocketMessage(kind="close", close_code=1009, close_reason="message too big")
    )
    payload_message = _upstream_websocket_payload_too_large_message()
    assert "1009" in payload_message
    assert "message too big" in payload_message
    assert "reduce the request size" in payload_message
    # The generic disconnect wording stays available (and unchanged) for
    # every other close shape; the classified error never reuses it.
    assert "response.completed" in close_message
    assert "response.completed" not in payload_message


@pytest.mark.asyncio
@pytest.mark.parametrize("method,payload", [("send_text", "{}"), ("send_bytes", b"{}")])
@pytest.mark.parametrize(
    ("received", "sent", "peer_first", "code", "close_code"),
    [
        (1009, 1009, True, "stream_incomplete", 1009),
        (1009, None, None, "stream_incomplete", 1009),
        (1009, 1009, False, UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE, None),
        (None, 1009, None, UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE, None),
        (1000, 1009, False, UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE, None),
        (1008, 1008, True, "upstream_unavailable", None),
    ],
)
async def test_send_exposes_1009_only_for_a_peer_first_close(
    method: str,
    payload: str | bytes,
    received: int | None,
    sent: int | None,
    peer_first: bool | None,
    code: str,
    close_code: int | None,
) -> None:
    close = ConnectionClosedError(
        Close(received, "untrusted peer reason") if received is not None else None,
        Close(sent, "") if sent is not None else None,
        peer_first,
    )
    adapter = WebsocketsUpstreamWebSocket(cast(Any, SimpleNamespace(send=AsyncMock(side_effect=close))))
    with pytest.raises(UpstreamWebSocketTransportError) as error:
        await getattr(adapter, method)(payload)
    assert error.value.error_code == code
    assert error.value.close_code == close_code
    assert "untrusted peer reason" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_close_semantics", [False, True])
@pytest.mark.parametrize("peer_first", [False, True])
async def test_direct_receive_exposes_1009_only_for_a_peer_first_close(
    preserve_close_semantics: bool, peer_first: bool
) -> None:
    close = Close(1009, "")
    adapter = WebsocketsUpstreamWebSocket(
        cast(Any, SimpleNamespace(recv=AsyncMock(side_effect=ConnectionClosedError(close, close, peer_first)))),
        preserve_close_semantics=preserve_close_semantics,
    )
    message = await adapter.receive()
    if peer_first:
        assert message.kind == ("close" if preserve_close_semantics else "error")
        assert (message.close_code, message.error_code) == (1009, None)
    else:
        assert message.kind == "error"
        assert (message.close_code, message.error_code) == (None, UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "close_code", "code"),
    [
        (aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 1009, "too big"), 1009, None),
        (aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None), None, UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE),
        (
            aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, aiohttp.WebSocketError(1009, "over limit"), None),
            None,
            UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
        ),
    ],
)
async def test_routed_receive_requires_an_actual_peer_close_frame(
    message: aiohttp.WSMessage, close_code: int | None, code: str | None
) -> None:
    adapter = CodexUpstreamWebSocket(
        cast(Any, SimpleNamespace(receive=AsyncMock(return_value=message), close_code=1009))
    )
    result = await adapter.receive()
    assert (result.close_code, result.error_code) == (close_code, code)
