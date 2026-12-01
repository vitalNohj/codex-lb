import json

import pytest
from pydantic import ValidationError

from app.modules.proxy.search import (
    SearchAdmission,
    SearchLimitExceeded,
    SearchRequest,
    build_alpha_search_payload,
    normalize_alpha_search_results,
)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, {"q": "search terms"}),
        ({"max_results": 20, "domains": []}, {"q": "search terms"}),
        (
            {"recency_days": 0, "domains": ["example.org"]},
            {"q": "search terms", "recency": 0, "domains": ["example.org"]},
        ),
    ],
)
def test_build_alpha_search_payload(params: dict[str, object], expected: dict[str, object]) -> None:
    request = SearchRequest.model_validate({"query": " search terms ", **params})
    body = json.loads(build_alpha_search_payload(request))
    assert set(body) == {"id", "model", "commands"}
    assert body["id"].startswith("search_session_")
    assert body["model"] == "gpt-4o"
    assert body["commands"] == {"search_query": [expected], "response_length": "short"}
    assert request.max_results == params.get("max_results", 8)


@pytest.mark.parametrize(
    "body",
    [
        {"query": "   "},
        {"query": "term", "max_results": 0},
        {"query": "term", "max_results": 21},
        {"query": "term", "max_results": "8"},
        {"query": "term", "recency_days": True},
        {"query": "term", "domains": "example.org"},
        {"query": "term", "domains": [" "]},
    ],
)
def test_search_rejects_invalid_requests(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SearchRequest.model_validate(body)


def test_normalize_search_keeps_ranked_web_links_and_supported_fields() -> None:
    body = json.dumps(
        {
            "output": "not part of the normalized response",
            "results": [
                {"ref_id": "ref0"},
                None,
                {"url": "javascript:alert(1)"},
                {"url": "https://user:password@example.org"},
                {
                    "url": " https://example.org/first ",
                    "title": " First ",
                    "snippet": " Snippet ",
                    "domain": " example.org ",
                    "published": " 2026-01-02 ",
                    "type": "search_result",
                    "ref_id": "ref1",
                },
                {"url": "http://example.org/second", "title": 22, "snippet": " "},
                {"url": "https://example.org/over-limit"},
            ],
        }
    ).encode()
    results = normalize_alpha_search_results(body, max_results=2)
    assert [result.model_dump(exclude_none=True) for result in results] == [
        {
            "url": "https://example.org/first",
            "title": "First",
            "snippet": "Snippet",
            "domain": "example.org",
            "published": "2026-01-02",
        },
        {"url": "http://example.org/second", "title": "http://example.org/second", "snippet": ""},
    ]


@pytest.mark.parametrize("body", [b"invalid JSON", b"{}", b'{"results": null}', b"[]"])
def test_normalize_search_rejects_invalid_upstream_envelope(body: bytes) -> None:
    with pytest.raises(ValueError):
        normalize_alpha_search_results(body, max_results=8)


def test_normalize_search_allows_empty_results() -> None:
    assert normalize_alpha_search_results(b'{"results": []}', max_results=8) == []


def test_search_admission_uses_a_rolling_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.proxy.search as search

    now = 100.0
    monkeypatch.setattr(search, "time", type("Clock", (), {"monotonic": staticmethod(lambda: now)}))
    admission = SearchAdmission()
    for now in (100.0, 110.0):
        with admission.admit("key", per_minute=2, max_concurrent=4):
            pass
    now = 159.25
    with pytest.raises(SearchLimitExceeded) as exc_info, admission.admit("key", per_minute=2, max_concurrent=4):
        pytest.fail("rate limit did not reject a third call")
    assert exc_info.value.code == "search_rate_limit_exceeded"
    assert exc_info.value.retry_after == 1
    now = 160.0
    with admission.admit("key", per_minute=2, max_concurrent=4):
        pass
