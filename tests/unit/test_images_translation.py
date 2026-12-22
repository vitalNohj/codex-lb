"""Unit tests for the OpenAI Images <-> Responses translation layer."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, cast

import pytest

from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.images import V1ImageResponse, V1ImagesEditsForm, V1ImagesGenerationsRequest
from app.core.openai.model_registry import (
    MODEL_SOURCE_KIND_SUBSCRIPTION,
    ReasoningLevel,
    UpstreamModel,
    get_model_registry,
)
from app.core.types import JsonValue
from app.modules.proxy import images_service


def _tool(responses: Any, index: int = 0) -> Mapping[str, JsonValue]:
    """Return ``responses.tools[index]`` as a typed mapping for ``ty``.

    The Responses request models tools as ``list[JsonValue]``; ``ty`` cannot
    narrow to a mapping for chained subscripting in tests, so we cast at the
    one place we use this access pattern.
    """
    return cast(Mapping[str, JsonValue], responses.tools[index])


def _input_msg(responses: Any, index: int = 0) -> Mapping[str, JsonValue]:
    """Return ``responses.input[index]`` as a typed mapping for ``ty``."""
    return cast(Mapping[str, JsonValue], responses.input[index])


def _content_list(message: Mapping[str, JsonValue]) -> list[JsonValue]:
    """Return ``message['content']`` as a typed list for ``ty``."""
    return cast(list[JsonValue], message["content"])


def _content_part(message: Mapping[str, JsonValue], index: int) -> Mapping[str, JsonValue]:
    """Return one content part as a typed mapping for ``ty``."""
    return cast(Mapping[str, JsonValue], _content_list(message)[index])


def _image_response(result: Any) -> V1ImageResponse:
    """Narrow ``images_response_from_responses`` to ``V1ImageResponse`` for tests."""
    assert isinstance(result, V1ImageResponse)
    return result


def _as_mapping(value: Any) -> Mapping[str, JsonValue]:
    return cast(Mapping[str, JsonValue], value)


# ---------------------------------------------------------------------------
# Request translation
# ---------------------------------------------------------------------------


class TestImagesGenerationToResponsesRequest:
    def test_minimal_generation_payload(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate({"model": "gpt-image-2", "prompt": "tiny red circle"})
        responses = images_service.images_generation_to_responses_request(payload, host_model="gpt-5.6-luna")
        assert responses.model == "gpt-5.6-luna"
        assert responses.store is False
        # The internal Responses request is always streamed because the
        # upstream backend rejects non-streaming requests that include the
        # image_generation tool. Public non-streaming clients are served by
        # draining the upstream stream into a JSON envelope.
        assert responses.stream is True
        assert "image generator" in responses.instructions
        assert isinstance(responses.input, list)
        assert _input_msg(responses)["role"] == "user"
        assert _content_list(_input_msg(responses)) == [{"type": "input_text", "text": "tiny red circle"}]
        assert len(responses.tools) == 1
        tool = _tool(responses)
        assert tool["type"] == "image_generation"
        assert tool["model"] == "gpt-image-2"
        # ``n`` is intentionally not forwarded into the tool config because
        # the upstream image_generation tool does not accept it.
        assert "n" not in tool
        assert tool["size"] == "auto"
        assert tool["quality"] == "auto"
        assert tool["background"] == "auto"
        assert tool["output_format"] == "png"
        assert tool["output_compression"] == 100
        assert tool["moderation"] == "auto"
        # partial_images is omitted on non-streaming requests.
        assert "partial_images" not in tool
        assert "input_fidelity" not in tool

    def test_stream_with_partial_images_passes_through(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate(
            {
                "model": "gpt-image-2",
                "prompt": "moon",
                "stream": True,
                "partial_images": 2,
                "size": "1024x1024",
                "quality": "low",
                "n": 1,
            }
        )
        responses = images_service.images_generation_to_responses_request(payload, host_model="gpt-5.6-luna")
        assert responses.stream is True
        tool = _tool(responses)
        assert tool["partial_images"] == 2
        # ``n`` is dropped from the tool config; see the docstring on
        # _image_tool_request. The Images-API layer enforces n bounds.
        assert "n" not in tool
        assert tool["size"] == "1024x1024"
        assert tool["quality"] == "low"

    def test_partial_images_omitted_when_not_streaming(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate(
            {
                "model": "gpt-image-2",
                "prompt": "moon",
                "stream": False,
                "partial_images": 2,
            }
        )
        responses = images_service.images_generation_to_responses_request(payload, host_model="gpt-5.6-luna")
        assert "partial_images" not in _tool(responses)

    def test_host_model_replaces_public_model(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate({"model": "gpt-image-2", "prompt": "blue square"})
        responses = images_service.images_generation_to_responses_request(payload, host_model="gpt-5.6-luna")
        # The public model only appears in tools[0].model — never on the
        # outer Responses ``model`` field.
        assert responses.model == "gpt-5.6-luna"
        assert _tool(responses)["model"] == "gpt-image-2"


class TestImagesEditToResponsesRequest:
    def test_single_image_edit_payload(self) -> None:
        form = V1ImagesEditsForm.model_validate(
            {"model": "gpt-image-1", "prompt": "make it green", "size": "1024x1024"}
        )
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        responses = images_service.images_edit_to_responses_request(
            form,
            host_model="gpt-5.6-luna",
            images=[images_service.image_data_url(png_bytes, "image/png")],
            mask=None,
        )
        # Exactly one input message containing the prompt and one input_image
        # data URL.
        assert len(cast(list[JsonValue], responses.input)) == 1
        content = _content_list(_input_msg(responses))
        assert content[0] == {"type": "input_text", "text": "make it green"}
        image_part = _as_mapping(content[1])
        assert image_part["type"] == "input_image"
        image_url = cast(str, image_part["image_url"])
        assert image_url.startswith("data:image/png;base64,")
        decoded = base64.b64decode(image_url.split(",", 1)[1])
        assert decoded == png_bytes

    def test_mask_is_appended_with_hint_in_prompt(self) -> None:
        form = V1ImagesEditsForm.model_validate({"model": "gpt-image-1", "prompt": "edit this", "size": "1024x1024"})
        responses = images_service.images_edit_to_responses_request(
            form,
            host_model="gpt-5.6-luna",
            images=[images_service.image_data_url(b"image-bytes", "image/png")],
            mask=images_service.image_data_url(b"mask-bytes", "image/png"),
        )
        content = _content_list(_input_msg(responses))
        # Prompt picks up the mask hint.
        first_part = _as_mapping(content[0])
        assert first_part["type"] == "input_text"
        text_value = cast(str, first_part["text"])
        assert "edit this" in text_value
        assert "mask" in text_value.lower()
        # Two input_image parts: source + mask.
        image_parts = [
            part for part in (cast(Mapping[str, JsonValue], p) for p in content) if part.get("type") == "input_image"
        ]
        assert len(image_parts) == 2

    def test_no_images_raises(self) -> None:
        form = V1ImagesEditsForm.model_validate({"model": "gpt-image-1", "prompt": "edit"})
        with pytest.raises(ValueError):
            images_service.images_edit_to_responses_request(
                form,
                host_model="gpt-5.6-luna",
                images=[],
                mask=None,
            )

    def test_input_fidelity_passes_through_to_tool(self) -> None:
        form = V1ImagesEditsForm.model_validate(
            {
                "model": "gpt-image-1",
                "prompt": "edit",
                "size": "1024x1024",
                "input_fidelity": "high",
            }
        )
        responses = images_service.images_edit_to_responses_request(
            form,
            host_model="gpt-5.6-luna",
            images=[images_service.image_data_url(b"data", "image/png")],
            mask=None,
        )
        assert _tool(responses)["input_fidelity"] == "high"


# ---------------------------------------------------------------------------
# Relay options: prompt mode, relay model, relay reasoning effort
# ---------------------------------------------------------------------------


def _catalog_model(
    slug: str,
    *,
    efforts: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max"),
    default_effort: str = "medium",
    modalities: tuple[str, ...] = ("text", "image"),
    source_kind: str = MODEL_SOURCE_KIND_SUBSCRIPTION,
) -> UpstreamModel:
    return UpstreamModel(
        slug=slug,
        display_name=slug,
        description=slug,
        context_window=128000,
        input_modalities=modalities,
        supported_reasoning_levels=tuple(ReasoningLevel(effort=effort, description=effort) for effort in efforts),
        default_reasoning_level=default_effort,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus"}),
        source_kind=source_kind,
    )


async def _serve(*models: UpstreamModel) -> None:
    await get_model_registry().update({"plus": list(models)})


def _relay(**fields: Any) -> images_service.ImageRelayOptions:
    values: dict[str, Any] = {
        "prompt_mode": None,
        "relay_model": None,
        "relay_reasoning_effort": None,
        "has_input_images": False,
    }
    values.update(fields)
    return images_service.resolve_image_relay_options(**values)


class TestResolveImageRelayOptions:
    @pytest.mark.asyncio
    async def test_defaults_to_verbatim_gpt_6_luna_and_low(self) -> None:
        await _serve(_catalog_model("gpt-6-luna"), _catalog_model("gpt-5.6-luna"))
        assert _relay() == images_service.ImageRelayOptions(
            prompt_mode="verbatim", model="gpt-6-luna", reasoning_effort="low"
        )

    @pytest.mark.asyncio
    async def test_rewrite_defaults_to_medium(self) -> None:
        await _serve(_catalog_model("gpt-6-luna"))
        relay = _relay(prompt_mode="Rewrite")
        assert (relay.prompt_mode, relay.reasoning_effort) == ("rewrite", "medium")

    @pytest.mark.asyncio
    async def test_default_relay_falls_back_to_host_order_without_gpt_6_luna(self) -> None:
        await _serve(_catalog_model("gpt-5.5", efforts=("low", "medium", "high", "xhigh")))
        assert _relay().model == "gpt-5.5"

    def test_cold_registry_uses_the_bootstrap_host(self) -> None:
        # The bootstrap catalog has no gpt-6-luna, so the next image host applies.
        assert _relay().model == "gpt-5.6-sol"

    @pytest.mark.asyncio
    async def test_default_effort_never_fails_the_request(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", efforts=("medium", "high"), default_effort="high"))
        assert _relay().reasoning_effort == "high"

    @pytest.mark.asyncio
    async def test_explicit_model_and_effort_pass_through(self) -> None:
        await _serve(_catalog_model("gpt-6-luna"), _catalog_model("gpt-6-sol"))
        relay = _relay(relay_model="gpt-6-sol", relay_reasoning_effort="XHigh", has_input_images=True)
        assert (relay.model, relay.reasoning_effort) == ("gpt-6-sol", "xhigh")

    @pytest.mark.asyncio
    async def test_minimal_maps_to_lowest_advertised_and_none_passes(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", efforts=("medium", "high")))
        assert _relay(relay_reasoning_effort="minimal").reasoning_effort == "medium"
        assert _relay(relay_reasoning_effort="none").reasoning_effort == "none"

    @pytest.mark.asyncio
    async def test_minimal_uses_effort_rank_not_catalog_order(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", efforts=("high", "xhigh", "low", "medium")))
        assert _relay(relay_reasoning_effort="minimal").reasoning_effort == "low"

    @pytest.mark.asyncio
    async def test_catalog_ultra_counts_as_its_wire_value_max(self) -> None:
        await _serve(
            _catalog_model("gpt-6-luna", efforts=("low", "medium", "high", "xhigh", "ultra")),
            _catalog_model("gpt-5.5", efforts=("low", "medium", "high", "xhigh")),
        )
        assert _relay(relay_reasoning_effort="max").reasoning_effort == "max"
        relay = images_service.apply_enforced_relay_reasoning_effort(_relay(), "max")
        assert relay.reasoning_effort == "max"
        with pytest.raises(ClientPayloadError) as exc_info:
            images_service.apply_enforced_relay_reasoning_effort(_relay(relay_model="gpt-5.5"), "max")
        assert "The API key enforces reasoning effort 'max'" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_catalog_default_ultra_counts_as_max(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", efforts=("high", "ultra"), default_effort="ultra"))
        assert _relay().reasoning_effort == "max"

    @pytest.mark.asyncio
    async def test_default_relay_for_edits_skips_text_only_candidates(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", modalities=("text",)), _catalog_model("gpt-5.6-sol"))
        assert _relay().model == "gpt-6-luna"
        assert _relay(has_input_images=True).model == "gpt-5.6-sol"

    @pytest.mark.asyncio
    async def test_unknown_modalities_do_not_block_edits(self) -> None:
        await _serve(_catalog_model("gpt-6-luna", modalities=()), _catalog_model("gpt-6-sol", modalities=()))
        assert _relay(has_input_images=True).model == "gpt-6-luna"
        assert _relay(relay_model="gpt-6-sol", has_input_images=True).model == "gpt-6-sol"

    @pytest.mark.asyncio
    async def test_edit_refuses_a_text_only_last_resort_relay(self) -> None:
        await _serve(_catalog_model("gpt-5.6-sol", modalities=("text",)))
        assert _relay().model == "gpt-5.6-sol"
        with pytest.raises(ClientPayloadError) as exc_info:
            _relay(has_input_images=True)
        assert exc_info.value.param == "relay_model"
        assert "The default relay model 'gpt-5.6-sol' does not accept input images" in str(exc_info.value)

    @pytest.mark.parametrize(
        ("fields", "param", "message"),
        [
            ({"prompt_mode": "expand"}, "prompt_mode", "Invalid prompt_mode 'expand'"),
            ({"relay_model": "gpt-9-unknown"}, "relay_model", "Unknown relay_model 'gpt-9-unknown'"),
            ({"relay_model": " "}, "relay_model", "Unknown relay_model"),
            ({"relay_model": "gpt-image-2"}, "relay_model", "Unknown relay_model 'gpt-image-2'"),
            ({"relay_reasoning_effort": "huge"}, "relay_reasoning_effort", "Invalid relay_reasoning_effort 'huge'"),
            (
                {"relay_model": "gpt-5.5", "relay_reasoning_effort": "max"},
                "relay_reasoning_effort",
                "relay_model 'gpt-5.5' does not support relay_reasoning_effort 'max'",
            ),
            (
                {"relay_model": "text-only", "has_input_images": True},
                "relay_model",
                "relay_model 'text-only' does not accept input images",
            ),
            ({"relay_model": "source-model"}, "relay_model", "Unknown relay_model 'source-model'"),
        ],
    )
    @pytest.mark.asyncio
    async def test_invalid_fields_are_refused_not_replaced(
        self, fields: dict[str, Any], param: str, message: str
    ) -> None:
        await _serve(
            _catalog_model("gpt-6-luna"),
            _catalog_model("gpt-5.5", efforts=("low", "medium", "high", "xhigh")),
            _catalog_model("text-only", modalities=("text",)),
            _catalog_model("source-model", source_kind="openai_compatible"),
        )
        with pytest.raises(ClientPayloadError) as exc_info:
            _relay(**fields)
        assert exc_info.value.param == param
        assert exc_info.value.code == "invalid_request_error"
        assert message in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_suppressed_model_is_refused(self) -> None:
        registry = get_model_registry()
        luna = _catalog_model("gpt-6-luna")
        sol = _catalog_model("gpt-6-sol")
        await registry.update({"plus": [luna, sol]}, per_account_results={"acct": ("plus", [luna, sol])})
        await registry.update({"plus": [luna]}, per_account_results={"acct": ("plus", [luna])})
        assert registry.is_suppressed_model("gpt-6-sol")
        with pytest.raises(ClientPayloadError):
            _relay(relay_model="gpt-6-sol")


class TestRelayRequestShape:
    def test_verbatim_keeps_todays_instructions(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate({"prompt": "fox"})
        responses = images_service.images_generation_to_responses_request(
            payload.model_copy(update={"model": "gpt-image-2"}),
            host_model="gpt-6-luna",
            prompt_mode="verbatim",
            reasoning_effort="low",
        )
        assert responses.instructions == (
            "You are an image generator. When asked, you MUST call the image_generation tool exactly once and "
            "return only that tool call. Do not produce any additional text output. Mirror the user's request "
            "verbatim into the tool's prompt argument."
        )
        assert responses.reasoning is not None and responses.reasoning.effort == "low"
        assert responses.tool_choice == {"type": "image_generation"}

    def test_rewrite_uses_rewrite_instructions_for_edits(self) -> None:
        form = V1ImagesEditsForm.model_validate({"model": "gpt-image-2", "prompt": "add a hat"})
        responses = images_service.images_edit_to_responses_request(
            form,
            host_model="gpt-6-sol",
            images=["data:image/png;base64,ZGF0YQ=="],
            mask=None,
            prompt_mode="rewrite",
            reasoning_effort="high",
        )
        assert responses.model == "gpt-6-sol"
        assert "Study the user's request and every attached input image" in responses.instructions
        assert "word for word" in responses.instructions
        assert "Mirror the user's request verbatim" not in responses.instructions
        assert responses.reasoning is not None and responses.reasoning.effort == "high"
        assert responses.tool_choice == {"type": "image_generation"}
        assert _tool(responses)["action"] == "edit"

    def test_reasoning_is_omitted_without_an_effort(self) -> None:
        payload = V1ImagesGenerationsRequest.model_validate({"model": "gpt-image-2", "prompt": "fox"})
        responses = images_service.images_generation_to_responses_request(payload, host_model="gpt-6-luna")
        assert responses.reasoning is None


# ---------------------------------------------------------------------------
# Non-streaming response translation
# ---------------------------------------------------------------------------


class TestImagesResponseFromResponses:
    def test_single_image_extracted(self) -> None:
        upstream = {
            "id": "resp_abc",
            "status": "completed",
            "output": [
                {
                    "type": "image_generation_call",
                    "id": "ig_1",
                    "status": "completed",
                    "result": "BASE64DATA==",
                    "revised_prompt": "a tiny red circle on white",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                }
            ],
            "tool_usage": {"image_gen": {"input_tokens": 12, "output_tokens": 84}},
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        response = _image_response(result)
        assert len(response.data) == 1
        assert response.data[0].b64_json == "BASE64DATA=="
        assert response.data[0].revised_prompt == "a tiny red circle on white"
        assert response.usage is not None
        assert response.usage.input_tokens == 12
        assert response.usage.output_tokens == 84
        assert response.usage.total_tokens == 96

    def test_multiple_images_in_output(self) -> None:
        upstream = {
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": "thinking"},
                {
                    "type": "image_generation_call",
                    "status": "completed",
                    "result": "AAAA",
                },
                {
                    "type": "image_generation_call",
                    "status": "completed",
                    "result": "BBBB",
                    "revised_prompt": "second image",
                },
                {"type": "message", "role": "assistant", "content": []},
            ],
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        response = _image_response(result)
        assert [d.b64_json for d in response.data] == ["AAAA", "BBBB"]
        assert response.data[0].revised_prompt is None
        assert response.data[1].revised_prompt == "second image"

    def test_failed_image_returns_error_envelope(self) -> None:
        upstream = {
            "status": "completed",
            "output": [
                {
                    "type": "image_generation_call",
                    "status": "failed",
                    "error": {
                        "code": "content_policy_violation",
                        "message": "not allowed",
                        "type": "invalid_request_error",
                    },
                }
            ],
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        assert isinstance(result, dict)
        assert result["error"]["code"] == "content_policy_violation"
        assert result["error"]["message"] == "not allowed"

    def test_no_image_items_returns_error(self) -> None:
        upstream = {"status": "completed", "output": []}
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        assert isinstance(result, dict)
        assert result["error"]["code"] == "image_generation_failed"

    def test_empty_result_returns_error(self) -> None:
        upstream = {
            "status": "completed",
            "output": [{"type": "image_generation_call", "status": "completed", "result": ""}],
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        assert isinstance(result, dict)
        assert result["error"]["code"] == "image_generation_failed"

    def test_missing_output_returns_error(self) -> None:
        upstream = {"status": "completed"}
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        assert isinstance(result, dict)

    def test_partial_usage_falls_through(self) -> None:
        upstream = {
            "status": "completed",
            "output": [{"type": "image_generation_call", "status": "completed", "result": "AA"}],
            "tool_usage": {"image_gen": {"input_tokens": 5}},
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        response = _image_response(result)
        assert response.usage is not None
        assert response.usage.input_tokens == 5
        assert response.usage.output_tokens is None
        assert response.usage.total_tokens is None


# ---------------------------------------------------------------------------
# SSE translation
# ---------------------------------------------------------------------------


def _sse(payload: dict[str, object]) -> str:
    return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"


async def _stream(events: list[str]) -> AsyncIterator[str]:
    for event in events:
        yield event


def _events_from_translated_stream(blocks: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in blocks:
        if not block.strip():
            continue
        if block.strip() == "data: [DONE]":
            events.append({"type": "[DONE]"})
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
                break
    return events


class TestTranslateResponsesStreamToImagesStream:
    @pytest.mark.asyncio
    async def test_partial_then_completed_produces_canonical_events(self) -> None:
        upstream_events = [
            _sse({"type": "response.created", "response": {"id": "resp_x"}}),
            _sse({"type": "response.in_progress"}),
            _sse({"type": "response.output_item.added", "item": {"type": "reasoning"}}),
            _sse({"type": "response.output_item.done", "item": {"type": "reasoning", "summary": "s"}}),
            _sse({"type": "response.image_generation_call.in_progress"}),
            _sse({"type": "response.image_generation_call.generating"}),
            _sse(
                {
                    "type": "response.image_generation_call.partial_image",
                    "partial_image_b64": "PARTIAL_0",
                    "partial_image_index": 0,
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                    "output_index": 1,
                    "sequence_number": 7,
                    "item_id": "ig_1",
                }
            ),
            _sse(
                {
                    "type": "response.image_generation_call.partial_image",
                    "partial_image_b64": "PARTIAL_1",
                    "partial_image_index": 1,
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                    "output_index": 1,
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_1",
                        "status": "completed",
                        "result": "FINAL_B64",
                        "revised_prompt": "tiny red circle",
                        "size": "1024x1024",
                        "quality": "low",
                        "background": "auto",
                        "output_format": "png",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "resp_x", "tool_usage": {"image_gen": {"input_tokens": 1, "output_tokens": 2}}},
                }
            ),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        types = [e["type"] for e in events]
        assert types == [
            "image_generation.partial_image",
            "image_generation.partial_image",
            "image_generation.completed",
            "[DONE]",
        ]
        assert events[0]["b64_json"] == "PARTIAL_0"
        assert events[0]["partial_image_index"] == 0
        assert events[0]["size"] == "1024x1024"
        # Internal-only fields are dropped.
        assert "sequence_number" not in events[0]
        assert "item_id" not in events[0]
        assert events[1]["b64_json"] == "PARTIAL_1"
        assert events[1]["partial_image_index"] == 1
        assert events[2]["b64_json"] == "FINAL_B64"
        assert events[2]["revised_prompt"] == "tiny red circle"
        # ``usage`` is attached only on the final completed event from the
        # trailing ``response.completed`` payload (the ``output_item.done``
        # event itself does not carry ``tool_usage``).
        assert events[2]["usage"]["input_tokens"] == 1
        assert events[2]["usage"]["output_tokens"] == 2

    @pytest.mark.asyncio
    async def test_response_failed_yields_single_error_event(self) -> None:
        upstream_events = [
            _sse({"type": "response.created", "response": {"id": "resp_y"}}),
            _sse(
                {
                    "type": "response.failed",
                    "response": {
                        "error": {
                            "code": "rate_limit_exceeded",
                            "message": "too many",
                            "type": "rate_limit_error",
                        }
                    },
                }
            ),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        assert [e["type"] for e in events] == ["error", "[DONE]"]
        assert events[0]["error"]["code"] == "rate_limit_exceeded"
        assert events[0]["error"]["message"] == "too many"

    @pytest.mark.asyncio
    async def test_failed_image_generation_call_yields_error(self) -> None:
        upstream_events = [
            _sse(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "image_generation_call",
                        "status": "failed",
                        "error": {
                            "code": "content_policy_violation",
                            "message": "blocked",
                            "type": "invalid_request_error",
                        },
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {}}),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        assert [e["type"] for e in events] == ["error", "[DONE]"]
        assert events[0]["error"]["code"] == "content_policy_violation"

    @pytest.mark.asyncio
    async def test_truncated_stream_emits_synthetic_error(self) -> None:
        # No terminal event from upstream.
        upstream_events: list[str] = []
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        assert [e["type"] for e in events] == ["error", "[DONE]"]
        assert events[0]["error"]["code"] == "image_generation_failed"

    @pytest.mark.asyncio
    async def test_error_event_passes_through(self) -> None:
        upstream_events = [
            _sse(
                {
                    "type": "error",
                    "error": {
                        "code": "server_error",
                        "message": "boom",
                        "type": "server_error",
                    },
                }
            ),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        assert [e["type"] for e in events] == ["error", "[DONE]"]
        assert events[0]["error"]["code"] == "server_error"


# ---------------------------------------------------------------------------
# Stream -> non-streaming collector
# ---------------------------------------------------------------------------


class TestCollectResponsesStreamForImages:
    @pytest.mark.asyncio
    async def test_completed_returns_response_with_merged_output(self) -> None:
        upstream_events = [
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "status": "completed",
                        "result": "ABC",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_z",
                        "tool_usage": {"image_gen": {"input_tokens": 4, "output_tokens": 6}},
                    },
                }
            ),
        ]
        response, error = await images_service.collect_responses_stream_for_images(_stream(upstream_events))
        assert error is None
        assert response is not None
        assert response["id"] == "resp_z"
        output = cast(list[JsonValue], response["output"])
        first_item = cast(Mapping[str, JsonValue], output[0])
        assert first_item["result"] == "ABC"
        tool_usage = cast(Mapping[str, JsonValue], response["tool_usage"])
        image_gen = cast(Mapping[str, JsonValue], tool_usage["image_gen"])
        assert image_gen["output_tokens"] == 6

    @pytest.mark.asyncio
    async def test_response_incomplete_returns_error_envelope(self) -> None:
        """``response.incomplete`` must surface as an error in non-streaming
        collect, matching the streaming translator's behaviour. Returning a
        200 image envelope on a half-finished response would silently
        promote partial output to success.
        """
        upstream_events = [
            _sse(
                {
                    "type": "response.incomplete",
                    "response": {"id": "resp_inc", "status": "incomplete"},
                }
            ),
        ]
        response, error = await images_service.collect_responses_stream_for_images(_stream(upstream_events))
        assert response is None
        assert error is not None
        assert error["error"]["code"] == "image_generation_failed"

    @pytest.mark.asyncio
    async def test_late_failed_after_completed_is_ignored(self) -> None:
        """Once ``response.completed`` is captured, a trailing
        ``response.failed`` (e.g. transport-level error during cleanup)
        must NOT invalidate the already-received image result.
        """
        upstream_events = [
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_late",
                        "status": "completed",
                        "result": "GOODB64",
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {"id": "resp_late"}}),
            _sse(
                {
                    "type": "response.failed",
                    "response": {"error": {"code": "transport_error", "message": "late"}},
                }
            ),
        ]
        response, error = await images_service.collect_responses_stream_for_images(_stream(upstream_events))
        assert error is None
        assert response is not None
        assert response["id"] == "resp_late"

    @pytest.mark.asyncio
    async def test_late_error_event_after_completed_is_ignored(self) -> None:
        upstream_events = [
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_late",
                        "status": "completed",
                        "result": "GOODB64",
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {"id": "resp_late"}}),
            _sse({"type": "error", "error": {"code": "transport_error", "message": "late"}}),
        ]
        response, error = await images_service.collect_responses_stream_for_images(_stream(upstream_events))
        assert error is None
        assert response is not None

    @pytest.mark.asyncio
    async def test_response_failed_returns_error_envelope(self) -> None:
        upstream_events = [
            _sse(
                {
                    "type": "response.failed",
                    "response": {
                        "error": {
                            "code": "rate_limit_exceeded",
                            "message": "slow down",
                            "type": "rate_limit_error",
                        }
                    },
                }
            ),
        ]
        response, error = await images_service.collect_responses_stream_for_images(_stream(upstream_events))
        assert response is None
        assert error is not None
        assert error["error"]["code"] == "rate_limit_exceeded"

    @pytest.mark.asyncio
    async def test_truncated_stream_returns_error(self) -> None:
        response, error = await images_service.collect_responses_stream_for_images(_stream([]))
        assert response is None
        assert error is not None
        assert error["error"]["code"] == "image_generation_failed"

    @pytest.mark.asyncio
    async def test_captured_response_id_populated_during_collect(self) -> None:
        upstream_events = [
            _sse({"type": "response.created", "response": {"id": "resp_collect_id"}}),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_xx",
                        "status": "completed",
                        "result": "AAAA",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "resp_collect_id"},
                }
            ),
        ]
        captured: dict[str, object] = {}
        response, error = await images_service.collect_responses_stream_for_images(
            _stream(upstream_events), captured=captured
        )
        assert error is None
        assert response is not None
        assert captured.get("response_id") == "resp_collect_id"


class TestStreamingMultiImage:
    @pytest.mark.asyncio
    async def test_multiple_completed_image_items_are_all_emitted(self) -> None:
        """When upstream emits multiple ``image_generation_call`` completions in
        a single response, the translator must forward every one to the client
        in arrival order. Only the last completion carries ``usage`` to match
        the canonical OpenAI Images streaming shape.
        """
        upstream_events = [
            _sse({"type": "response.created", "response": {"id": "resp_multi"}}),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_first",
                        "status": "completed",
                        "result": "FIRST_B64",
                        "size": "1024x1024",
                        "quality": "low",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_second",
                        "status": "completed",
                        "result": "SECOND_B64",
                        "size": "1024x1024",
                        "quality": "low",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_multi",
                        "tool_usage": {"image_gen": {"input_tokens": 3, "output_tokens": 11}},
                    },
                }
            ),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        completed = [e for e in events if e["type"] == "image_generation.completed"]
        assert [e["b64_json"] for e in completed] == ["FIRST_B64", "SECOND_B64"]
        # Only the final completion carries usage.
        assert "usage" not in completed[0]
        assert completed[1]["usage"]["input_tokens"] == 3
        assert completed[1]["usage"]["output_tokens"] == 11


class TestStreamingCapturesResponseId:
    @pytest.mark.asyncio
    async def test_translate_populates_captured_response_id(self) -> None:
        upstream_events = [
            _sse({"type": "response.created", "response": {"id": "resp_stream_id"}}),
            _sse(
                {
                    "type": "response.image_generation_call.partial_image",
                    "item_id": "ig_zz",
                    "output_index": 0,
                    "partial_image_b64": "AAAA",
                    "partial_image_index": 0,
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "opaque",
                    "output_format": "png",
                    "sequence_number": 1,
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_zz",
                        "status": "completed",
                        "result": "BBBB",
                    },
                }
            ),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": "resp_stream_id", "tool_usage": {"image_gen": {"input_tokens": 1}}},
                }
            ),
        ]
        captured: dict[str, object] = {}
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(
                _stream(upstream_events), captured=captured
            )
        ]
        # translator must reach a terminal event before captured is read by
        # the caller; the response_id is captured on the first event whose
        # ``response.id`` is present (typically ``response.created``).
        assert captured.get("response_id") == "resp_stream_id"
        events = _events_from_translated_stream(translated_blocks)
        assert any(e["type"] == "image_generation.completed" for e in events)


# ---------------------------------------------------------------------------
# Misc utilities
# ---------------------------------------------------------------------------


class TestDecodeDataUrl:
    def test_round_trip(self) -> None:
        raw = b"hello world"
        encoded = base64.b64encode(raw).decode("ascii")
        decoded, mime = images_service.decode_data_url(f"data:image/png;base64,{encoded}")
        assert decoded == raw
        assert mime == "image/png"

    def test_rejects_non_data_url(self) -> None:
        with pytest.raises(ValueError):
            images_service.decode_data_url("https://example.com/x.png")

    def test_rejects_invalid_base64(self) -> None:
        with pytest.raises(ValueError):
            images_service.decode_data_url("data:image/png;base64,!!!")


class TestStreamingEditEventNames:
    @pytest.mark.asyncio
    async def test_translator_emits_image_edit_events_when_is_edit_true(self) -> None:
        """``/v1/images/edits`` callers must receive ``image_edit.*`` events,
        not ``image_generation.*``, to match the canonical OpenAI Images
        streaming vocabulary that SDKs listen for.
        """
        upstream_events = [
            _sse(
                {
                    "type": "response.image_generation_call.partial_image",
                    "item_id": "ig_e",
                    "output_index": 0,
                    "partial_image_b64": "EDITPARTIAL",
                    "partial_image_index": 0,
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_e",
                        "status": "completed",
                        "result": "EDITFINAL",
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {"id": "resp_e"}}),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(
                _stream(upstream_events), is_edit=True
            )
        ]
        events = _events_from_translated_stream(translated_blocks)
        types = [e["type"] for e in events]
        assert "image_edit.partial_image" in types
        assert "image_edit.completed" in types
        # Must NOT emit the generation event names on the edits path.
        assert not any(t.startswith("image_generation.") for t in types)


class TestStreamingCreatedAtAndUsageDetails:
    @pytest.mark.asyncio
    async def test_partial_and_completed_events_include_created_at(self) -> None:
        """OpenAI Images stream event schemas expose ``created_at`` on
        both partial and completed events. We synthesize a value when
        upstream omits it.
        """
        upstream_events = [
            _sse(
                {
                    "type": "response.image_generation_call.partial_image",
                    "item_id": "ig_t",
                    "output_index": 0,
                    "partial_image_b64": "PB64",
                    "partial_image_index": 0,
                    "size": "1024x1024",
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "image_generation_call",
                        "id": "ig_t",
                        "status": "completed",
                        "result": "DONE_B64",
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {"id": "resp_t"}}),
        ]
        translated_blocks = [
            block
            async for block in images_service.translate_responses_stream_to_images_stream(_stream(upstream_events))
        ]
        events = _events_from_translated_stream(translated_blocks)
        for e in events:
            if e["type"] in ("image_generation.partial_image", "image_generation.completed"):
                assert isinstance(e.get("created_at"), int) and e["created_at"] > 0


class TestUsageDetailPreservation:
    def test_input_and_output_tokens_details_are_forwarded(self) -> None:
        upstream = {
            "status": "completed",
            "output": [
                {
                    "type": "image_generation_call",
                    "status": "completed",
                    "result": "B64",
                }
            ],
            "tool_usage": {
                "image_gen": {
                    "input_tokens": 11,
                    "output_tokens": 22,
                    "total_tokens": 33,
                    "input_tokens_details": {"text_tokens": 11, "image_tokens": 0},
                    "output_tokens_details": {"image_tokens": 22},
                }
            },
        }
        result = images_service.images_response_from_responses(_as_mapping(upstream))
        response = _image_response(result)
        assert response.usage is not None
        assert response.usage.input_tokens_details == {"text_tokens": 11, "image_tokens": 0}
        assert response.usage.output_tokens_details == {"image_tokens": 22}
