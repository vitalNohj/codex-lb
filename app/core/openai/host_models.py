"""Internal Responses model selection for images and default account probes."""

from app.core.openai.model_registry import MODEL_SOURCE_KIND_SUBSCRIPTION, UpstreamModel, get_model_registry

_HOST_MODEL_CANDIDATES = ("gpt-5.6-luna", "gpt-5.5")

#: Preferred relay (host) model for the Images routes. When the catalog does
#: not serve it, Images fall back to :func:`resolve_default_host_model`.
DEFAULT_IMAGE_RELAY_MODEL = "gpt-6-luna"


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


def resolve_default_image_relay_model(*, require_image_input: bool = False) -> str:
    """The first served model of ``gpt-6-luna``, then the default host order.

    With ``require_image_input``, a candidate whose catalog entry lists no
    ``image`` input modality is skipped. If no candidate qualifies, the
    result is ``gpt-5.6-luna``, as for :func:`resolve_default_host_model`.
    """
    for slug in (DEFAULT_IMAGE_RELAY_MODEL, *_HOST_MODEL_CANDIDATES):
        if not is_served_host_model(slug):
            continue
        metadata = host_model_metadata(slug)
        # An empty modality list means unknown (the catalog omitted it), not text-only.
        if (
            require_image_input
            and metadata is not None
            and metadata.input_modalities
            and "image" not in metadata.input_modalities
        ):
            continue
        return slug
    return _HOST_MODEL_CANDIDATES[0]
