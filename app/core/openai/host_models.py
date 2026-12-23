"""Internal Responses model selection for images and default account probes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace

from app.core.balancer import (
    TRAFFIC_CLASS_FOREGROUND,
    AccountState,
    TrafficClass,
    select_account,
)
from app.core.openai.model_registry import (
    MODEL_SOURCE_KIND_SUBSCRIPTION,
    ModelRegistry,
    UpstreamModel,
    get_model_registry,
)
from app.core.plan_types import account_plan_matches_allowed

_HOST_MODEL_CANDIDATES = ("gpt-5.6-luna", "gpt-5.5")

#: Preferred relay (host) model for the Images routes.
DEFAULT_IMAGE_RELAY_MODEL = "gpt-6-luna"

#: Used when no Images candidate qualifies; existing error handling then applies.
_IMAGE_HOST_FALLBACK_MODEL = "gpt-5.6-sol"

#: ``gpt-5.6-luna`` is absent on purpose: it rejects the forced image tool.
_IMAGE_HOST_MODEL_CANDIDATES = (DEFAULT_IMAGE_RELAY_MODEL, _IMAGE_HOST_FALLBACK_MODEL, "gpt-6-astra", "gpt-5.5")


def is_served_host_model(slug: str) -> bool:
    """Whether the subscription catalog serves ``slug`` as a Responses host.

    The slug needs nonempty plan visibility, no suppression, and (when the
    registry has its metadata) a subscription source, because Images requests
    always go to Codex accounts.
    """
    registry = get_model_registry()
    if not registry.plan_types_for_model(slug) or registry.is_suppressed_model(slug):
        return False
    model = host_model_metadata(slug)
    return model is None or model.source_kind == MODEL_SOURCE_KIND_SUBSCRIPTION


def host_model_metadata(slug: str) -> UpstreamModel | None:
    """The catalog entry for ``slug``, or ``None`` when the registry has none."""
    models = get_model_registry().get_models_with_fallback()
    return models.get(slug) or models.get(slug.strip().lower())


def resolve_default_host_model() -> str:
    """Prefer a visible current host; catalog visibility is not account entitlement."""
    registry = get_model_registry()
    for slug in _HOST_MODEL_CANDIDATES:
        if registry.plan_types_for_model(slug) and not registry.is_suppressed_model(slug):
            return slug
    return _HOST_MODEL_CANDIDATES[0]


def _image_host_candidates(registry: ModelRegistry, *, require_image_input: bool) -> list[str]:
    """The served Images hosts in preference order.

    With ``require_image_input``, a candidate whose catalog entry lists no
    ``image`` input modality is skipped. An empty list means unknown (the
    catalog omitted it), not text-only.
    """
    get_models = getattr(registry, "get_models_with_fallback", None)
    models = get_models() if callable(get_models) else {}
    candidates: list[str] = []
    for slug in _IMAGE_HOST_MODEL_CANDIDATES:
        if not registry.plan_types_for_model(slug) or registry.is_suppressed_model(slug):
            continue
        metadata = models.get(slug)
        if metadata is not None:
            if metadata.source_kind != MODEL_SOURCE_KIND_SUBSCRIPTION:
                continue
            if require_image_input and metadata.input_modalities and "image" not in metadata.input_modalities:
                continue
        candidates.append(slug)
    return candidates


def _model_account_ids_for_scope(
    registry: ModelRegistry,
    slug: str,
    *,
    scoped_account_ids: Collection[str],
) -> AbstractSet[str] | None:
    snapshot_getter = getattr(registry, "get_snapshot", None)
    snapshot = snapshot_getter() if callable(snapshot_getter) else None
    snapshot_account_plans = getattr(snapshot, "account_plans", None) if snapshot is not None else None
    account_indexes_cover_selection = isinstance(snapshot_account_plans, Mapping) and all(
        account_id in snapshot_account_plans for account_id in scoped_account_ids
    )
    account_ids_for_model = getattr(registry, "account_ids_for_model", None)
    raw_model_account_ids = (
        account_ids_for_model(slug) if callable(account_ids_for_model) and account_indexes_cover_selection else None
    )
    return raw_model_account_ids if isinstance(raw_model_account_ids, AbstractSet) else None


def _is_image_host_eligible_for_scope(
    registry: ModelRegistry,
    slug: str,
    *,
    scoped_account_plans: Mapping[str, str] | None = None,
    scoped_account_states: Sequence[AccountState] | None = None,
    now: float | None = None,
    ignore_standard_quota: bool = False,
    bypass_quota_exceeded: bool = False,
    bypass_quota_exceeded_account_ids: Collection[str] | None = None,
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
) -> bool:
    model_plans = registry.plan_types_for_model(slug)
    if not model_plans or registry.is_suppressed_model(slug):
        return False
    if scoped_account_states is not None:
        if not scoped_account_states:
            return False
        model_account_ids = _model_account_ids_for_scope(
            registry,
            slug,
            scoped_account_ids=[state.account_id for state in scoped_account_states],
        )
        matching_states = [
            replace(state)
            for state in scoped_account_states
            if (model_account_ids is None or state.account_id in model_account_ids)
            and account_plan_matches_allowed(state.plan_type or "", model_plans)
        ]
        if not matching_states:
            return False
        selection = select_account(
            matching_states,
            now=now,
            allow_backoff_fallback=True,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            bypass_quota_exceeded=bypass_quota_exceeded,
            bypass_quota_exceeded_account_ids=bypass_quota_exceeded_account_ids,
            allow_usage_exhaustion_error=False,
        )
        return selection.account is not None
    if not scoped_account_plans:
        return False
    model_account_ids = _model_account_ids_for_scope(
        registry,
        slug,
        scoped_account_ids=scoped_account_plans,
    )
    for account_id, plan_type in scoped_account_plans.items():
        if model_account_ids is not None and account_id not in model_account_ids:
            continue
        if account_plan_matches_allowed(plan_type, model_plans):
            return True
    return False


def resolve_image_host_model(
    *,
    scoped_account_plans: Mapping[str, str] | None = None,
    scoped_account_states: Sequence[AccountState] | None = None,
    now: float | None = None,
    ignore_standard_quota: bool = False,
    bypass_quota_exceeded: bool = False,
    bypass_quota_exceeded_account_ids: Collection[str] | None = None,
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    require_image_input: bool = False,
) -> str:
    """Select a Responses host that supports the image_generation tool."""
    registry = get_model_registry()
    for slug in _image_host_candidates(registry, require_image_input=require_image_input):
        if scoped_account_plans is None and scoped_account_states is None:
            return slug
        if _is_image_host_eligible_for_scope(
            registry,
            slug,
            scoped_account_plans=scoped_account_plans,
            scoped_account_states=scoped_account_states,
            now=now,
            ignore_standard_quota=ignore_standard_quota,
            bypass_quota_exceeded=bypass_quota_exceeded,
            bypass_quota_exceeded_account_ids=bypass_quota_exceeded_account_ids,
            traffic_class=traffic_class,
        ):
            return slug
    return _IMAGE_HOST_FALLBACK_MODEL


async def resolve_image_host_model_async(
    *,
    is_eligible: Callable[[str], Awaitable[bool]],
    require_image_input: bool = False,
) -> str:
    """Select a Responses image host using an async per-candidate eligibility check."""
    registry = get_model_registry()
    for slug in _image_host_candidates(registry, require_image_input=require_image_input):
        if await is_eligible(slug):
            return slug
    return _IMAGE_HOST_FALLBACK_MODEL
