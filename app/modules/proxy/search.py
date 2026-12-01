from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from math import ceil
from typing import Annotated, NotRequired, TypedDict
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.clients.proxy import ProxyResponseError

_MAX_QUERY_LENGTH = 4096
_RATE_WINDOW_SECONDS = 60


class SearchRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_MAX_QUERY_LENGTH)]
    max_results: int = Field(default=8, ge=1, le=20)
    recency_days: int | None = Field(default=None, ge=0)
    domains: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=253)]] | None = (
        Field(default=None, max_length=20)
    )


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str
    domain: str | None = None
    published: str | None = None


class SearchResponse(BaseModel):
    results: list[SearchResult]
    request_id: str


class _AlphaSearchQuery(TypedDict):
    q: str
    recency: NotRequired[int]
    domains: NotRequired[list[str]]


def build_alpha_search_payload(request: SearchRequest) -> bytes:
    # Same single-query command as pi-gpt-search 1.1.0. The result limit is
    # applied on the way back; alpha/search does not take a max_results field.
    query: _AlphaSearchQuery = {"q": request.query}
    if request.recency_days is not None:
        query["recency"] = request.recency_days
    if request.domains:
        query["domains"] = request.domains
    return json.dumps(
        {
            "id": f"search_session_{uuid4().hex}",
            "model": "gpt-4o",
            "commands": {"search_query": [query], "response_length": "short"},
        }
    ).encode()


def _nonblank(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _is_web_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def normalize_alpha_search_results(body: bytes, *, max_results: int) -> list[SearchResult]:
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(raw_results := payload.get("results"), list):
        raise ValueError("Search response does not have a results array")
    results: list[SearchResult] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = _nonblank(item.get("url"))
        if url is None or not _is_web_url(url):
            continue
        results.append(
            SearchResult(
                title=_nonblank(item.get("title")) or url,
                url=url,
                snippet=_nonblank(item.get("snippet")) or "",
                domain=_nonblank(item.get("domain")),
                published=_nonblank(item.get("published")),
            )
        )
        if len(results) == max_results:
            break
    return results


def is_search_upstream_timeout(error: ProxyResponseError) -> bool:
    if error.status_code in {408, 504} or error.payload["error"].get("code") == "upstream_request_timeout":
        return True
    # The direct and routed clients wrap transport exceptions before failover.
    cause = error.__cause__
    while cause is not None:
        if isinstance(cause, TimeoutError):
            return True
        cause = cause.__cause__
    return False


class SearchLimitExceeded(Exception):
    def __init__(self, code: str, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(slots=True)
class _KeyWindow:
    starts: deque[float] = field(default_factory=deque)
    in_flight: int = 0


class SearchAdmission:
    """Per-app, event-loop-local admission. Only admitted calls count towards the minute."""

    def __init__(self) -> None:
        self._keys: dict[str, _KeyWindow] = {}
        self._last_sweep = time.monotonic()

    @contextmanager
    def admit(self, key_id: str, *, per_minute: int, max_concurrent: int) -> Iterator[None]:
        now = time.monotonic()
        cutoff = now - _RATE_WINDOW_SECONDS
        if now - self._last_sweep >= _RATE_WINDOW_SECONDS:
            self._keys = {
                key: window
                for key, window in self._keys.items()
                if window.in_flight or (window.starts and window.starts[-1] > cutoff)
            }
            self._last_sweep = now
        window = self._keys.setdefault(key_id, _KeyWindow())
        while window.starts and window.starts[0] <= cutoff:
            window.starts.popleft()
        if len(window.starts) >= per_minute:
            retry_after = ceil(window.starts[-per_minute] - cutoff)
            raise SearchLimitExceeded("search_rate_limit_exceeded", "Search rate limit exceeded", max(1, retry_after))
        if window.in_flight >= max_concurrent:
            raise SearchLimitExceeded("search_concurrency_limit_exceeded", "Too many searches in progress", 1)
        window.starts.append(now)
        window.in_flight += 1
        try:
            yield
        finally:
            window.in_flight -= 1
