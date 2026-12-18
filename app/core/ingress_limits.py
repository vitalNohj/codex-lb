"""Fixed HTTP ingress body budgets (issue #1340 / PRINCIPLES.md P2).

Leaf module shared by the request-body guard middleware and the CLI so the
downstream websocket ceiling (``--ws-max-size``) stays in lockstep with the
whole-conversation HTTP budget instead of drifting as two hard-coded numbers.
"""

from __future__ import annotations

from typing import Final

# General raw and decompressed request-body budget for every guarded HTTP path.
MAX_DECOMPRESSED_BODY_BYTES: Final[int] = 32 * 1024 * 1024
# Whole-conversation ingress (Responses: ``/v1/responses``,
# ``/backend-api/codex/responses``, the ``/internal/bridge/responses`` owner
# forward; Chat Completions: ``/v1/chat/completions``): these clients resend the
# whole conversation history (inline screenshots and every image read included)
# in one request, so this budget is deliberately larger.
MAX_DECOMPRESSED_WHOLE_CONVERSATION_BODY_BYTES: Final[int] = 128 * 1024 * 1024
