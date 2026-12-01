from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from app.core.auth.dependencies import set_openai_error_format, validate_required_proxy_api_key
from app.core.auth.request_api_key import get_authenticated_api_key
from app.core.clients.proxy import (
    CODEX_ALPHA_SEARCH_PATH,
    CODEX_ALPHA_SEARCH_REQUEST_KIND,
    CODEX_LB_REQUIRED_CAPABILITY_HEADER,
    CodexControlResponse,
    ProxyResponseError,
)
from app.core.config.settings import get_settings
from app.core.errors import error_retry_after_seconds, openai_error
from app.core.exceptions import ProxyAuthError, ProxyRequiredCapabilityTransportError
from app.core.utils.request_id import ensure_request_id
from app.dependencies import ProxyContext, get_proxy_context
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy.search import (
    SearchAdmission,
    SearchLimitExceeded,
    SearchRequest,
    SearchResponse,
    SearchResult,
    build_alpha_search_payload,
    is_search_upstream_timeout,
    normalize_alpha_search_results,
)

_SEARCH_UPSTREAM_TIMEOUT_SECONDS = 15.0


async def _log_local_refusal(request: Request, started_at: float, code: str) -> None:
    # Until an account is selected, there is no account to log. For auth
    # failures there is also no verified key ID (never log the bearer itself).
    await get_proxy_context(request).service._write_request_log(
        account_id=None,
        api_key=get_authenticated_api_key(request.scope),
        request_id=ensure_request_id(None),
        model=None,
        latency_ms=int((time.monotonic() - started_at) * 1000),
        status="error",
        error_code=code,
        transport="http",
        request_kind=CODEX_ALPHA_SEARCH_REQUEST_KIND,
    )


def _rate_limit_response(code: str, message: str, retry_after: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content=openai_error(code, message, error_type="rate_limit_error"),
        headers={"Retry-After": str(max(1, retry_after))},
    )


class _SearchRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_search(request: Request) -> Response:
            started_at = time.monotonic()
            try:
                return await handle(request)
            except (ProxyAuthError, ProxyRequiredCapabilityTransportError) as exc:
                await _log_local_refusal(request, started_at, exc.code)
                raise
            except RequestValidationError:
                # The standard validation handler logs the input, which can
                # contain query text even when the JSON is invalid.
                await _log_local_refusal(request, started_at, "invalid_request_error")
                return JSONResponse(
                    status_code=400,
                    content=openai_error(
                        "invalid_request_error", "Invalid search payload", error_type="invalid_request_error"
                    ),
                )
            except SearchLimitExceeded as exc:
                await _log_local_refusal(request, started_at, exc.code)
                return _rate_limit_response(exc.code, str(exc), exc.retry_after)

        return handle_search


router = APIRouter(
    prefix="/v1",
    tags=["proxy"],
    dependencies=[Depends(set_openai_error_format)],
    route_class=_SearchRoute,
)


@router.post("/search", response_model=SearchResponse, response_model_exclude_none=True)
async def web_search(
    request: Request,
    payload: SearchRequest,
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData = Security(validate_required_proxy_api_key),
) -> SearchResponse | JSONResponse:
    if request.headers.getlist(CODEX_LB_REQUIRED_CAPABILITY_HEADER):
        raise ProxyRequiredCapabilityTransportError()
    settings = get_settings()
    budget = min(_SEARCH_UPSTREAM_TIMEOUT_SECONDS, settings.proxy_request_budget_seconds)
    admission: SearchAdmission = request.app.state.search_admission
    request_id = ensure_request_id(None)
    results: list[SearchResult] = []

    async def read_results(_account_id: str, response: CodexControlResponse) -> bool:
        try:
            if not 200 <= response.status_code < 300:
                raise ValueError("Search returned a non-success status")
            results.extend(normalize_alpha_search_results(response.body, max_results=payload.max_results))
        except (ValueError, RecursionError):
            raise ProxyResponseError(
                502, openai_error("upstream_unavailable", "Invalid upstream search response")
            ) from None
        return True

    # Do not let clients attach a Codex session, workspace ID, cookies or
    # upstream auth to this stateless endpoint. Only the proxy selects an
    # account and adds that account's subscription credentials.
    headers = {"content-type": "application/json", "accept": "application/json"}
    if useragent := request.headers.get("user-agent"):
        headers["user-agent"] = useragent
    with admission.admit(
        api_key.id,
        per_minute=settings.proxy_search_requests_per_minute,
        max_concurrent=settings.proxy_search_max_concurrent,
    ):
        try:
            async with asyncio.timeout(budget):
                await context.service.codex_control_request(
                    CODEX_ALPHA_SEARCH_PATH,
                    method="POST",
                    payload=build_alpha_search_payload(payload),
                    query_params=(),
                    headers=headers,
                    codex_session_affinity=False,
                    api_key=api_key,
                    success_gate=read_results,
                    request_budget_seconds=budget,
                )
        except ProxyResponseError as exc:
            if is_search_upstream_timeout(exc):
                return _timeout_response()
            if exc.status_code == 429:
                retry_after = exc.retry_after_seconds or error_retry_after_seconds(exc.payload["error"]) or 1
                return _rate_limit_response("rate_limit_exceeded", "Search upstream is rate limited", retry_after)
            return JSONResponse(
                status_code=503,
                content=openai_error("upstream_unavailable", "Search upstream is unavailable"),
            )
        except TimeoutError:
            return _timeout_response()
    return SearchResponse(results=results, request_id=request_id)


def _timeout_response() -> JSONResponse:
    return JSONResponse(
        status_code=504,
        content=openai_error("upstream_request_timeout", "Search upstream timed out"),
    )
