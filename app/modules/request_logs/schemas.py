from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from app.modules.shared.schemas import DashboardModel


class RequestLogCostBreakdown(DashboardModel):
    input_usd: float | None = None
    cached_input_usd: float | None = None
    cache_write_input_usd: float | None = None
    output_usd: float | None = None
    total_usd: float | None = None


class RequestLogEntry(DashboardModel):
    sticky_key_source: str | None = None
    sticky_kind: str | None = None
    sticky_key_hash: str | None = None
    requested_at: datetime
    conversation_id: str | None = None
    account_id: str | None = None
    plan_type: str | None = None
    api_key_id: str | None = None
    api_key_name: str | None = None
    request_id: str
    archive_request_id: str | None = None
    request_kind: str = "normal"
    connection_request_kind: str | None = None
    model: str
    # Alias pool requests only: the target that served the request and how many
    # targets were tried. Null for every other request.
    upstream_model: str | None = None
    pool_attempts: int | None = None
    source: str | None = None
    sidecar_account_label: str | None = None
    sidecar_provider: str | None = None
    sidecar_auth_index: str | None = None
    sidecar_route: str | None = None
    model_source_id: str | None = None
    model_source_kind: str | None = None
    useragent: str | None = None
    useragent_group: str | None = None
    client_ip: str | None = None
    transport: str | None = None
    upstream_transport: str | None = None
    upstream_proxy_route_mode: str | None = None
    upstream_proxy_pool_id: str | None = None
    upstream_proxy_endpoint_id: str | None = None
    upstream_proxy_fallback_used: bool | None = None
    upstream_proxy_fail_closed_reason: str | None = None
    service_tier: str | None = None
    requested_service_tier: str | None = None
    actual_service_tier: str | None = None
    status: str
    error_code: str | None = None
    error_message: str | None = None
    failure_phase: str | None = None
    failure_detail: str | None = None
    failure_exception_type: str | None = None
    upstream_status_code: int | None = None
    upstream_error_code: str | None = None
    bridge_stage: str | None = None
    tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    output_tokens_raw: int | None = None
    reasoning_tokens: int | None = None
    cached_input_tokens: int | None = None
    # Prompt-cache write tokens, part of ``input_tokens`` like the cached reads.
    cache_write_input_tokens: int | None = None
    reasoning_effort: str | None = None
    requested_reasoning_effort: str | None = None
    cost_usd: float | None = None
    # Where ``cost_usd`` came from. ``upstream_billed`` is the amount the serving
    # integration reported debiting; ``catalog_calculated`` is published token
    # rates multiplied by recorded usage, which is a list price rather than the
    # actual debit. NULL means unknown, not billed.
    cost_source: str | None = None
    # Outcome of external list-price resolution. NULL for integrations that do not
    # participate at all, which the UI renders as ``--``.
    price_status: str | None = None
    cost_breakdown: RequestLogCostBreakdown = Field(default_factory=RequestLogCostBreakdown)
    reference_cost_usd: float | None = None
    savings_usd: float | None = None
    latency_ms: int | None = None
    latency_first_token_ms: int | None = None
    latency_queue_ms: int | None = None


class RequestLogConversation(DashboardModel):
    request_count: int
    aggregated_cost_usd: float


class RequestLogsResponse(DashboardModel):
    requests: list[RequestLogEntry] = Field(default_factory=list)
    total: int
    has_more: bool
    conversation: RequestLogConversation | None = None


class RequestLogModelOption(DashboardModel):
    model: str
    reasoning_effort: str | None = None


class RequestLogApiKeyOption(DashboardModel):
    id: str
    name: str
    key_prefix: str | None = None


class RequestLogUpstreamOption(DashboardModel):
    id: str
    type: Literal["subscription_pool", "model_source"]
    display_name: str | None = None
    model_source_kind: str | None = None
    is_deleted: bool = False


class RequestLogFilterOptionsResponse(DashboardModel):
    account_ids: list[str] = Field(default_factory=list)
    model_options: list[RequestLogModelOption] = Field(default_factory=list)
    api_keys: list[RequestLogApiKeyOption] = Field(default_factory=list)
    statuses: list[str] = Field(default_factory=list)
    upstreams: list[RequestLogUpstreamOption] = Field(default_factory=list)


class ConversationModelEffort(DashboardModel):
    model: str
    reasoning_effort: str | None = None


class ConversationModelStat(DashboardModel):
    model_effort: ConversationModelEffort
    reqs: int
    total_elapsed_time: int
    total_input_tokens: int
    cached_input_tokens: int | None
    total_output_tokens: int
    total_cost_usd: float


class ConversationEntry(DashboardModel):
    conversation_id: str
    first_request: datetime
    last_request: datetime
    request_count: int
    representative_account: str | None = None
    remaining_account_count: int
    api_key_id: str | None = None
    api_key_name: str | None = None
    representative_model: str | None = None
    remaining_model_count: int
    total_tokens: int
    cached_input_tokens: int | None
    total_cost_usd: float


class ConversationsResponse(DashboardModel):
    conversations: list[ConversationEntry] = Field(default_factory=list)
    total: int
    has_more: bool


class ConversationDetailsResponse(DashboardModel):
    conversation_id: str
    start: datetime
    latest: datetime
    account_count: int
    total_elapsed_time: int
    dominant_useragent_group: str | None = None
    model_stats: list[ConversationModelStat] = Field(default_factory=list)
