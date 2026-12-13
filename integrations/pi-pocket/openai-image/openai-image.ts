/**
 * OpenAI Image: Generate and edit images with your Pi Pocket ChatGPT sign-in or a configured image server.
 * A request sends the prompt and any input images either with your ChatGPT access token to chatgpt.com or with
 * your API key to the configured server. Each image is saved in the session's folder and shown in the chat.
 */
import { Buffer } from "node:buffer";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { open, readdir } from "node:fs/promises";
import { basename, join } from "node:path";
import { fileURLToPath } from "node:url";
import { type Context, withAbortSignal, withoutAbortSignal } from "@earendil-works/chord/context";
import { resizeImage } from "@earendil-works/pi-coding-agent";
import { defineExtension, defineTool, section, type ToolExecutionApi } from "@earendil-works/pi-durable";
import { clampThinkingLevel, getSupportedThinkingLevels, type ModelThinkingLevel } from "@earendil-works/pi-ai";
import { arr, int, obj, oneOf, opt, str } from "@earendil-works/pi-schema";
import type { Host, Web } from "./_pocket.d.ts";

// The Codex Responses backend and the client identity that Codex LB uses for ChatGPT accounts
// (app/core/clients/proxy.py, app/core/clients/codex_version_snapshot.py).
const CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses";
const CODEX_VERSION = "0.163.0";
const CODEX_USER_AGENT = `codex_cli_rs/${CODEX_VERSION} (Mac OS 26.5.0; arm64) iTerm.app/3.6.10`;
// Codex LB's default relay models for image requests, in order (app/core/openai/host_models.py).
const HOST_MODELS = ["gpt-6-luna", "gpt-5.6-luna", "gpt-5.5"];
const FALLBACK_HOST_MODEL = "gpt-5.6-luna";
const IMAGE_MODEL = "gpt-image-2";
// The instructions that Codex LB sends for each prompt mode (app/modules/proxy/images_service.py).
const INSTRUCTIONS: Readonly<Record<PromptMode, string>> = {
    verbatim: "You are an image generator. When asked, you MUST call the image_generation tool exactly once and "
        + "return only that tool call. Do not produce any additional text output. Mirror the user's request verbatim into "
        + "the tool's prompt argument.",
    rewrite: "You are an image prompt writer for an image generator. Study the user's request and every attached "
        + "input image. Rewrite the request into one complete, detailed image prompt: keep every requested "
        + "detail; copy any exact or quoted text word for word and say where it goes; for each input image, say "
        + "what it shows, its role (base, reference, or insert), and what must stay unchanged; add only "
        + "specifics that help the image, such as subject, composition, style, and lighting, and never change "
        + "what was asked. Then you MUST call the image_generation tool exactly once with that prompt and return "
        + "only that tool call. Do not produce any additional text output.",
};
const PROMPT_MODES = ["verbatim", "rewrite"] as const;
const THINKING_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;
// The relay thinking when neither the call nor the settings choose one, as Codex LB does: low to copy, medium to rewrite.
const AUTO_THINKING: Readonly<Record<PromptMode, Thinking>> = { verbatim: "low", rewrite: "medium" };
// Codex LB request fields for the relay. Other servers, such as the OpenAI API, refuse them.
const RELAY_PARAMS = new Set(["prompt_mode", "relay_model", "relay_reasoning_effort"]);
const RELAY_REFUSED = new Set(["model_not_allowed", "reasoning_effort_not_allowed"]);
// The mask hint follows the Images API rule that transparent areas are the ones to edit. Codex LB's hint says the
// opposite, "non-transparent"; this drop-in keeps one rule for both paths, the one its tools describe.
const MASK_HINT = "\n\n(The final attached image is a mask: only modify the regions where the mask is fully transparent, and keep the rest unchanged.)";

const IMAGE_GUIDE = [
    "For an explicit size, both sides must be multiples of 16 and at most 3840 px. The long side can be at most 3 times the short side. The total must be 655,360 to 8,294,400 pixels.",
    "Name the use case (such as a mockup, identity-preserve, or compositing). For complex prompts, use the labels that help: Use case, Input images, Subject, Style/medium, Composition/framing, Lighting/mood, Constraints, and Avoid. Put exact text in quotes and say where it goes.",
    "Clarify detailed requests without adding requirements. Add useful details only to generic requests. Inspect the result. If it misses the request, try once more with one targeted change and repeat what must stay unchanged.",
].join("\n");

const EDIT_GUIDE = [
    "Honor the requested output size or shape. If none is requested, read the base image's pixel dimensions. Use them if valid; otherwise scale and round both sides within the size limits to keep its aspect ratio as close as possible.",
    'Label each input by what it shows and its role (base, reference, or insert), not by position alone. Example: "Use the black-and-white photo of the man in the desert as the base. Take only the face from the portrait of the man with glasses."',
    "Say what to change and what to keep unchanged: pose, framing, lighting, film grain, and color or black-and-white. For a likeness, keep identity features from the reference (such as beard and glasses) and match the base image's tone and grain.",
    "For a local edit, describe the region to edit and ask to keep everything outside unchanged. For exact pixels outside the edit, composite the edited region onto the original.",
].join("\n");
const MAKE_MASK = "On a route that follows this rule, use a mask to target one region such as a face. Make a separate opaque PNG at the base image's size and erase only the region to edit to full transparency. Omit the mask if you do not have a valid one.";

const TIMEOUT_MINUTES = 10;
const MAX_INPUT_BYTES = 49_999_999;
const MAX_RESPONSE_BYTES = 96 * 1024 * 1024;
const MAX_ERROR_BYTES = 64 * 1024;
// How long to wait for the error body of an image server's 403 before it reports the plain refusal.
const REFUSAL_READ_MS = 5_000;
const MAX_INPUT_IMAGES = 16;
// What the chat model gets: the size that Pi's `read` tool uses by default. The saved file keeps every pixel.
const SHOWN_LIMITS = { maxWidth: 2000, maxHeight: 2000, maxBytes: 4.5 * 1024 * 1024 };

const SIGN_IN_AGAIN = "Could not use the ChatGPT sign-in. Sign in again in Pi Pocket (Menu → Providers).";
const NOT_SIGNED_IN = "Sign in to ChatGPT in Pi Pocket (Menu → Providers), or set a Server URL and API key in OpenAI Image settings.";
const KEY_REFUSED = "The image server refused the API key. Check OpenAI Image settings.";
const TIMED_OUT = `Image generation timed out after ${TIMEOUT_MINUTES} minutes. Try again, or ask for a smaller size or lower quality.`;
const STOPPED = "The image request was stopped.";
const POLICY = "OpenAI refused this image request under its content policy. Change the prompt and try again.";
const WEB_SCHEMES = new Set(["http:", "https:"]);
const QUOTA_CODES = new Set(["usage_limit_reached", "insufficient_quota", "usage_not_included"]);
const RATE_CODES = new Set(["rate_limit_exceeded", "rate_limit_error"]);
const POLICY_CODES = new Set(["content_policy_violation", "moderation_blocked", "image_generation_user_error", "safety_violation"]);
const INVALID_CODES = new Set(["invalid_request_error", "invalid_value", "invalid_image", "invalid_image_format", "image_too_large", "unsupported_value"]);

type PromptMode = typeof PROMPT_MODES[number];
type Thinking = typeof THINKING_LEVELS[number];
type Quality = "low" | "medium" | "high" | "auto";
type Background = "auto" | "opaque";
type Format = "png" | "jpeg" | "webp";
const MIME: Readonly<Record<Format, string>> = { png: "image/png", jpeg: "image/jpeg", webp: "image/webp" };

interface ImageOptions {
    prompt: string;
    size?: string;
    quality?: Quality;
    background?: Background;
    output_format?: Format;
    output_compression?: number;
}

interface RelayOptions {
    prompt_mode?: PromptMode;
    relay_model?: string;
    relay_thinking?: Thinking;
}

/** The relay for one call: an undefined model or thinking means automatic. */
export interface Relay {
    mode: PromptMode;
    model?: string;
    thinking?: Thinking;
}

interface InputImage {
    bytes: Uint8Array;
    mimeType: string;
    name: string;
}

interface Generated {
    bytes: Uint8Array;
    revisedPrompt?: string;
}

/** What may never reach the model's text: the bearer token or API key. */
type Secret = string;

function asRecord(value: unknown): Record<string, unknown> | undefined {
    return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function nonblank(value: unknown): string | undefined {
    return typeof value === "string" ? value.trim() || undefined : undefined;
}

function parseWebUrl(input: string): URL | undefined {
    try {
        const url = new URL(input);
        return WEB_SCHEMES.has(url.protocol) && !url.username && !url.password && !url.search && !url.hash ? url : undefined;
    } catch {
        return undefined;
    }
}

/** The OpenAI-compatible route under a base URL that ends in `/v1`, such as `https://api.openai.com/v1`. */
function serverRoute(base: URL, route: "generations" | "edits"): URL {
    // Set the path on a copy: resolving it as a reference could change the host (for example a path of `//other`).
    const url = new URL(base.href);
    url.pathname = `${base.pathname.replace(/\/+$/, "")}/images/${route}`;
    return url;
}

/** The `size` rules of Codex LB's gpt-image-2 validation (app/core/openai/images.py). */
export function sizeProblem(size: string): string | undefined {
    if (size === "auto") return undefined;
    const match = /^(\d{1,5})x(\d{1,5})$/.exec(size);
    if (!match) return "Use a size of auto or WIDTHxHEIGHT, such as 1024x1024.";
    const width = Number(match[1]);
    const height = Number(match[2]);
    if (width <= 0 || height <= 0) return "Both sides of the size must be more than 0.";
    if (width % 16 !== 0 || height % 16 !== 0) return "Both sides of the size must be multiples of 16.";
    if (Math.max(width, height) > 3840) return "Neither side of the size can be more than 3840 pixels.";
    if (Math.max(width, height) / Math.min(width, height) > 3) return "The long side of the size can be at most 3 times the short side.";
    const pixels = width * height;
    if (pixels < 655_360 || pixels > 8_294_400) return "The size must have from 655,360 to 8,294,400 pixels (for example 1024x1024 to 3840x2160).";
    return undefined;
}

function checkOptions(options: ImageOptions): void {
    if (!options.prompt.trim()) throw new Error("Enter a nonblank prompt.");
    const problem = options.size === undefined ? undefined : sizeProblem(options.size);
    if (problem) throw new Error(problem);
    if (options.output_compression !== undefined && (options.output_format ?? "png") === "png") {
        throw new Error("output_compression works only with the jpeg or webp output format.");
    }
}

/** The image type from its first bytes. Only these types are sent and saved. */
export function imageType(bytes: Uint8Array): Format | undefined {
    const at = (offset: number, text: string) => Buffer.from(bytes.subarray(offset, offset + text.length)).toString("latin1") === text;
    if (at(0, "\x89PNG\r\n\x1a\n")) return "png";
    if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return "jpeg";
    if (at(0, "RIFF") && at(8, "WEBP")) return "webp";
    return undefined;
}

function codexAccountId(token: string): string | undefined {
    const payload = token.split(".")[1];
    if (!payload) return undefined;
    try {
        // Pi's Codex client reads this claim too. OpenAI verifies the token.
        const claims = asRecord(JSON.parse(Buffer.from(payload, "base64url").toString("utf8")));
        return nonblank(asRecord(claims?.["https://api.openai.com/auth"])?.chatgpt_account_id);
    } catch {
        return undefined;
    }
}

async function codexLogin(models: ToolExecutionApi["models"], signal: AbortSignal) {
    // Use the same auth runtime as the session. It refreshes and saves OAuth credentials under Pi's lock.
    let token: string | undefined;
    try {
        const resolved = await models.getAuth("openai-codex", { signal });
        token = resolved?.source === "OAuth" ? nonblank(resolved.auth.apiKey) : undefined;
    } catch {
        throw abortError(signal) ?? new Error(SIGN_IN_AGAIN);
    }
    if (!token) throw new Error(NOT_SIGNED_IN);
    const accountId = codexAccountId(token);
    if (!accountId) throw new Error(SIGN_IN_AGAIN);
    return { token, accountId };
}

function codexModel(models: ToolExecutionApi["models"], id: string): ReturnType<ToolExecutionApi["models"]["getModel"]> | undefined {
    try {
        return models.getModel("openai-codex", id) ?? undefined;
    } catch {
        return undefined;
    }
}

/**
 * The relay model and reasoning effort for the ChatGPT sign-in, by Pi's rules for its ChatGPT models.
 * A chosen model that Pi does not list, or a chosen thinking level that the model does not support, fails.
 */
export function codexRelay(models: ToolExecutionApi["models"], relay: Relay): { model: string; effort?: string } {
    let id = relay.model;
    if (id === undefined) {
        // The first Codex LB default relay that Pi lists; if Pi lists none, Codex LB's own last resort.
        id = HOST_MODELS.find((candidate) => codexModel(models, candidate) !== undefined) ?? FALLBACK_HOST_MODEL;
    }
    const model = codexModel(models, id);
    if (!model) {
        if (relay.model === undefined) {
            // Pi cannot check a chosen level for a model that it does not list.
            if (relay.thinking !== undefined) {
                throw new Error(`Pi's ChatGPT model list has no default relay model, so it cannot check relay_thinking ${relay.thinking}. Choose a relay_model from the list, or use Auto thinking.`);
            }
            return { model: id, effort: AUTO_THINKING[relay.mode] };
        }
        throw new Error(`Pi's ChatGPT model list has no relay model ${JSON.stringify(id)}. Choose another relay model.`);
    }
    // Pi names "none" "off". An automatic level that the model does not support becomes the nearest one it does.
    const requested = relay.thinking ?? AUTO_THINKING[relay.mode];
    let level: ModelThinkingLevel = requested === "none" ? "off" : requested;
    if (!getSupportedThinkingLevels(model).includes(level)) {
        if (relay.thinking !== undefined) throw new Error(`The relay model ${id} does not support the thinking level ${requested}.`);
        level = clampThinkingLevel(model, level);
    }
    // The wire value, as Pi's ChatGPT provider sends it. A model without reasoning takes no reasoning field.
    if (!model.reasoning) return { model: id };
    const map = model.thinkingLevelMap as Record<string, string | null | undefined> | undefined;
    const wire = level === "off" ? map?.off ?? "none" : map?.[level] ?? level;
    // The ChatGPT backend drops "minimal"; Codex LB sends "low" for it as well.
    return { model: id, effort: wire === "minimal" ? "low" : wire };
}

/** The error for a stopped or timed-out request, or undefined while it runs. */
function abortError(signal: AbortSignal): Error | undefined {
    if (!signal.aborted) return undefined;
    const reason = signal.reason as { name?: unknown } | undefined;
    return new Error(reason?.name === "TimeoutError" ? TIMED_OUT : STOPPED);
}

function waitText(seconds: number): string {
    const minutes = Math.ceil(seconds / 60);
    if (seconds < 90) return `${Math.max(1, Math.round(seconds))} seconds`;
    if (minutes < 120) return `${minutes} minutes`;
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return rest ? `${hours} hours ${rest} minutes` : `${hours} hours`;
}

/** A code to look up in the fixed sets below. Upstream text can reflect credentials, so none of it is shown. */
function safeCode(value: unknown): string | undefined {
    return typeof value === "string" && /^[a-z][a-z0-9_.-]{0,63}$/i.test(value) ? value : undefined;
}

function resetSeconds(error: Record<string, unknown> | undefined, retryAfter: string | null, now: number): number | undefined {
    const inSeconds = error?.resets_in_seconds;
    if (typeof inSeconds === "number" && Number.isFinite(inSeconds) && inSeconds > 0) return inSeconds;
    const at = error?.resets_at;
    if (typeof at === "number" && Number.isFinite(at) && at * 1000 > now) return (at * 1000 - now) / 1000;
    if (retryAfter && /^\d{1,10}$/.test(retryAfter) && Number(retryAfter) > 0) return Number(retryAfter);
    return undefined;
}

/** Plain-English text for an upstream error object, from its code and type only. */
function upstreamError(error: Record<string, unknown> | undefined, retryAfter: string | null, status?: number): Error {
    const code = safeCode(error?.code);
    const type = safeCode(error?.type);
    const param = safeCode(error?.param);
    if (param && RELAY_PARAMS.has(param)) {
        return new Error(`The image server refused the ${param} value. Check the relay options of the call and OpenAI Image settings. Only Codex LB servers accept them.`);
    }
    const wait = resetSeconds(error, retryAfter, Date.now());
    const after = wait === undefined ? "" : ` It resets in about ${waitText(wait)}.`;
    if ((code && QUOTA_CODES.has(code)) || (type && QUOTA_CODES.has(type))) {
        return new Error(`The image limit of your plan or account is used up.${after}`);
    }
    if ((code && RATE_CODES.has(code)) || (type && RATE_CODES.has(type)) || status === 429) {
        return new Error(wait === undefined ? "Image generation is rate limited. Try again later." : `Image generation is rate limited. Try again in about ${waitText(wait)}.`);
    }
    if ((code && POLICY_CODES.has(code)) || (type && POLICY_CODES.has(type))) return new Error(POLICY);
    if ((code && INVALID_CODES.has(code)) || (type && INVALID_CODES.has(type))) {
        return new Error("The image service refused the request as invalid. Check the prompt, the options, and the input images.");
    }
    return new Error("Image generation failed. Try again.");
}

/** The next chunk of a body. A stop or time-out ends the read at once, even if the server stalls. */
async function readChunk(reader: ReadableStreamDefaultReader<Uint8Array>, signal: AbortSignal): Promise<ReadableStreamReadResult<Uint8Array>> {
    const aborted = abortError(signal);
    if (aborted) throw aborted;
    const cancel = () => { reader.cancel().catch(() => {}); };
    signal.addEventListener("abort", cancel, { once: true });
    try {
        const chunk = await reader.read();
        const stopped = abortError(signal);
        if (stopped) throw stopped;
        return chunk;
    } finally {
        signal.removeEventListener("abort", cancel);
    }
}

async function readBounded(response: Response, max: number, signal: AbortSignal): Promise<Uint8Array> {
    const reader = response.body?.getReader();
    if (!reader) return new Uint8Array();
    const chunks: Uint8Array[] = [];
    let bytes = 0;
    try {
        for (;;) {
            const { done, value } = await readChunk(reader, signal);
            if (done) break;
            bytes += value.byteLength;
            if (bytes > max) {
                reader.cancel().catch(() => {});
                throw new Error("The image response is too large.");
            }
            chunks.push(value);
        }
    } catch (error) {
        throw abortError(signal) ?? error;
    } finally {
        reader.releaseLock();
    }
    return Buffer.concat(chunks);
}

async function errorBody(response: Response, signal: AbortSignal): Promise<Record<string, unknown> | undefined> {
    try {
        const body = await readBounded(response, MAX_ERROR_BYTES, signal);
        const json = asRecord(JSON.parse(Buffer.from(body).toString("utf8")));
        // Both `{ error: {...} }` (OpenAI and Codex LB) and a bare error object (ChatGPT's `detail`) occur.
        return asRecord(json?.error) ?? asRecord(json?.detail) ?? json;
    } catch {
        // A stop or time-out while the body arrives is reported as such, not as the HTTP status.
        const aborted = abortError(signal);
        if (aborted) throw aborted;
        response.body?.cancel().catch(() => {});
        return undefined;
    }
}

/** The code of a refusal's error body, or undefined when it does not arrive within a few seconds. A stop still stops. */
async function refusalCode(response: Response, signal: AbortSignal): Promise<string | undefined> {
    try {
        return safeCode((await errorBody(response, AbortSignal.any([signal, AbortSignal.timeout(REFUSAL_READ_MS)])))?.code);
    } catch {
        const aborted = abortError(signal);
        if (aborted) throw aborted;
        response.body?.cancel().catch(() => {});
        return undefined;
    }
}

async function send(url: URL | string, init: RequestInit, signal: AbortSignal, refused: string, unreachable: string,
    readRefusal = false): Promise<Response> {
    let response: Response;
    try {
        // Never send credentials to a redirect target.
        response = await fetch(url, { ...init, method: "POST", redirect: "error", signal });
    } catch {
        throw abortError(signal) ?? new Error(unreachable);
    }
    if (response.ok) return response;
    // An image server's 403 can name the key's allowlist; other refusals are reported at once.
    if (response.status === 403 && readRefusal) {
        const code = await refusalCode(response, signal);
        if (code && RELAY_REFUSED.has(code)) throw new Error("The API key may not use gpt-image-2, the relay model, or the relay thinking level. Check its allowed models and efforts.");
        throw new Error(refused);
    }
    if (response.status === 401 || response.status === 403) {
        await response.body?.cancel().catch(() => {});
        throw new Error(refused);
    }
    if (response.status === 408 || response.status === 504) {
        await response.body?.cancel().catch(() => {});
        throw new Error(TIMED_OUT);
    }
    const error = await errorBody(response, signal);
    if (response.status === 429 || response.status === 400 || response.status === 422) {
        throw upstreamError(error, response.headers.get("retry-after"), response.status === 429 ? 429 : undefined);
    }
    const code = safeCode(error?.code);
    if (code && (POLICY_CODES.has(code) || QUOTA_CODES.has(code) || RATE_CODES.has(code))) throw upstreamError(error, null);
    throw new Error(`The image endpoint returned HTTP ${Number(response.status)}.`);
}

// ChatGPT sign-in: one Responses request with the forced image_generation tool, as Codex LB sends it.

function imageTool(options: ImageOptions, edit: boolean): Record<string, unknown> {
    return {
        type: "image_generation",
        model: IMAGE_MODEL,
        size: options.size ?? "auto",
        quality: options.quality ?? "auto",
        background: options.background ?? "auto",
        output_format: options.output_format ?? "png",
        output_compression: options.output_compression ?? 100,
        moderation: "auto",
        ...(edit ? { action: "edit" } : {}),
    };
}

export function codexRequestBody(relay: { mode: PromptMode; model: string; effort?: string }, options: ImageOptions, images: InputImage[],
    mask: InputImage | undefined) {
    const edit = images.length > 0;
    const attached = [...images, ...(mask ? [mask] : [])].map((image) => ({
        type: "input_image",
        image_url: `data:${image.mimeType};base64,${Buffer.from(image.bytes).toString("base64")}`,
    }));
    return {
        model: relay.model,
        instructions: INSTRUCTIONS[relay.mode],
        input: [{ type: "message", role: "user", content: [{ type: "input_text", text: mask ? `${options.prompt}${MASK_HINT}` : options.prompt }, ...attached] }],
        tools: [imageTool(options, edit)],
        tool_choice: { type: "image_generation" },
        ...(relay.effort === undefined ? {} : { reasoning: { effort: relay.effort } }),
        store: false,
        stream: true,
        include: [],
    };
}

/** Each `data:` payload of a server-sent event stream, parsed as JSON. */
async function* sseEvents(response: Response, signal: AbortSignal): AsyncGenerator<Record<string, unknown>> {
    const reader = response.body?.getReader();
    if (!reader) throw new Error("The image endpoint returned no response.");
    const decoder = new TextDecoder();
    let buffer = "";
    let bytes = 0;
    try {
        for (;;) {
            let chunk: ReadableStreamReadResult<Uint8Array>;
            try {
                chunk = await readChunk(reader, signal);
            } catch {
                throw abortError(signal) ?? new Error("The image response ended early. Try again.");
            }
            if (chunk.done) break;
            bytes += chunk.value.byteLength;
            if (bytes > MAX_RESPONSE_BYTES) throw new Error("The image response is too large.");
            buffer += decoder.decode(chunk.value, { stream: true });
            let end: RegExpExecArray | null;
            while ((end = /\r?\n\r?\n/.exec(buffer))) {
                const block = buffer.slice(0, end.index);
                buffer = buffer.slice(end.index + end[0].length);
                const data = block.split(/\r?\n/).filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n");
                if (!data || data === "[DONE]") continue;
                try {
                    const event = asRecord(JSON.parse(data));
                    if (event) yield event;
                } catch {
                    // Ignore an event that is not JSON, as Codex LB does.
                }
            }
        }
    } finally {
        // Do not wait for the cancel: the stream is done with either way.
        reader.cancel().catch(() => {});
        reader.releaseLock();
    }
}

async function codexImage(login: { token: Secret; accountId: string }, body: object, signal: AbortSignal): Promise<Generated> {
    const response = await send(CODEX_RESPONSES_URL, {
        headers: {
            authorization: `Bearer ${login.token}`,
            "chatgpt-account-id": login.accountId,
            accept: "text/event-stream",
            "content-type": "application/json",
            originator: "codex_cli_rs",
            version: CODEX_VERSION,
            "user-agent": CODEX_USER_AGENT,
        },
        body: JSON.stringify(body),
    }, signal, SIGN_IN_AGAIN, "Could not reach ChatGPT. Try again later.");

    let image: Generated | undefined;
    for await (const event of sseEvents(response, signal)) {
        const type = event.type;
        if (type === "response.output_item.done") {
            const item = asRecord(event.item);
            if (item?.type !== "image_generation_call") continue;
            if (item.status === "failed") throw upstreamError(asRecord(item.error), null);
            if (typeof item.result === "string" && item.result) {
                image = { bytes: Buffer.from(item.result, "base64"), revisedPrompt: nonblank(item.revised_prompt) };
            }
        } else if (type === "response.completed") {
            break;
        } else if (type === "response.failed") {
            throw upstreamError(asRecord(asRecord(event.response)?.error), null);
        } else if (type === "error") {
            throw upstreamError(asRecord(event.error) ?? event, null);
        } else if (type === "response.incomplete") {
            if (!image) throw new Error("ChatGPT stopped before the image was made. Try again.");
            break;
        }
    }
    if (!image) throw abortError(signal) ?? new Error("ChatGPT returned no image. Try again.");
    return image;
}

// Image server: the OpenAI-compatible Images API, as Codex LB serves it.

export function serverGenerationBody(options: ImageOptions, relay: Relay) {
    return {
        model: IMAGE_MODEL,
        prompt: options.prompt,
        n: 1,
        ...(options.size === undefined ? {} : { size: options.size }),
        ...(options.quality === undefined ? {} : { quality: options.quality }),
        ...(options.background === undefined ? {} : { background: options.background }),
        ...(options.output_format === undefined ? {} : { output_format: options.output_format }),
        ...(options.output_compression === undefined ? {} : { output_compression: options.output_compression }),
        // Send only what differs from Codex LB's defaults, so a server without the relay options still works by default.
        ...(relay.mode === "verbatim" ? {} : { prompt_mode: relay.mode }),
        ...(relay.model === undefined ? {} : { relay_model: relay.model }),
        ...(relay.thinking === undefined ? {} : { relay_reasoning_effort: relay.thinking }),
    };
}

export function serverEditForm(options: ImageOptions, relay: Relay, images: InputImage[], mask: InputImage | undefined): FormData {
    const form = new FormData();
    for (const [name, value] of Object.entries(serverGenerationBody(options, relay))) form.append(name, String(value));
    // The OpenAI SDK names one image `image` and several `image[]`.
    const field = images.length === 1 ? "image" : "image[]";
    for (const image of images) form.append(field, new Blob([Buffer.from(image.bytes)], { type: image.mimeType }), image.name);
    if (mask) form.append("mask", new Blob([Buffer.from(mask.bytes)], { type: mask.mimeType }), mask.name);
    return form;
}

async function serverImage(url: URL, key: Secret, body: FormData | string, signal: AbortSignal): Promise<Generated> {
    const response = await send(url, {
        headers: {
            authorization: `Bearer ${key}`,
            accept: "application/json",
            ...(typeof body === "string" ? { "content-type": "application/json" } : {}),
        },
        body,
    }, signal, KEY_REFUSED, "Could not reach the image server. Check the Server URL and use its final address, not a redirect.", true);
    let first: Record<string, unknown> | undefined;
    try {
        const json = asRecord(JSON.parse(Buffer.from(await readBounded(response, MAX_RESPONSE_BYTES, signal)).toString("utf8")));
        first = Array.isArray(json?.data) ? asRecord(json.data[0]) : undefined;
    } catch (error) {
        throw abortError(signal) ?? (error instanceof Error && error.message === "The image response is too large." ? error
            : new Error("The image server did not return valid JSON."));
    }
    if (typeof first?.b64_json !== "string" || !first.b64_json) throw new Error("The image server returned no image.");
    return { bytes: Buffer.from(first.b64_json, "base64"), revisedPrompt: nonblank(first.revised_prompt) };
}

// Files in the session's folder.

type Env = NonNullable<ToolExecutionApi["env"]>;

const TOO_LARGE = "The input images are larger than 50 MB together.";

/** Reads one input image if it fits in `budget`, the bytes that the call's input images may still use. */
async function readImage(env: Env, path: string, budget: number, context: Context, signal: AbortSignal, text: Host["text"]): Promise<InputImage> {
    const shown = text.quoted(path, 300);
    const info = await env.fileInfo(path, context);
    if (!info.ok) throw abortError(signal) ?? new Error(`Could not read the image ${shown}.`);
    if (info.value.kind !== "file") throw new Error(`${shown} is not a file.`);
    if (info.value.size > budget) throw new Error(TOO_LARGE);
    const read = await env.readBinaryFile(path, context);
    if (!read.ok) throw abortError(signal) ?? new Error(`Could not read the image ${shown}.`);
    // The file can grow between the two calls.
    if (read.value.byteLength > budget) throw new Error(TOO_LARGE);
    const format = imageType(read.value);
    if (!format) throw new Error(`${shown} is not a PNG, JPEG, or WebP image.`);
    return { bytes: read.value, mimeType: MIME[format], name: `${basename(path).replace(/[^\w.-]/g, "_") || "image"}` };
}

export function imageFileName(prompt: string, now: Date, format: Format, attempt: number): string {
    const stamp = now.toISOString().replace(/\.\d+Z$/, "").replace(/[-:]/g, "").replace("T", "-");
    const slug = prompt.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "") || "image";
    return `images/${stamp}-${slug}${attempt > 1 ? `-${attempt}` : ""}.${format === "jpeg" ? "jpg" : format}`;
}

// Pi's execution environment has no no-replace rename, so this extension's saves run one at a time: two calls
// that end in the same second cannot both take the same free name. Another program that makes the same file between
// the final check and rename is not guarded against (see the README).
let saving: Promise<unknown> = Promise.resolve();

/** `work`, or the stop or time-out error as soon as `signal` fires. The work itself goes on unwatched. */
function untilStopped<T>(work: Promise<T>, signal: AbortSignal): Promise<T> {
    return new Promise((resolve, reject) => {
        const stop = () => reject(abortError(signal));
        if (signal.aborted) {
            stop();
            return;
        }
        signal.addEventListener("abort", stop, { once: true });
        work.then(resolve, reject).finally(() => signal.removeEventListener("abort", stop));
    });
}

function saveImage(env: Env, prompt: string, now: Date, bytes: Uint8Array, format: Format, context: Context, signal: AbortSignal): Promise<string> {
    // Until the write starts, Stop or the deadline skips the call's turn. After that, wait for the save's result so an
    // image published by the final rename is always reported.
    const state = { writing: false };
    const turn = saving.then(() => saveFree(env, prompt, now, bytes, format, context, signal, state));
    saving = turn.catch(() => {});
    return new Promise((resolve, reject) => {
        const stop = () => {
            if (!state.writing) reject(abortError(signal));
        };
        if (signal.aborted) stop();
        else signal.addEventListener("abort", stop, { once: true });
        turn.then(resolve, reject).finally(() => signal.removeEventListener("abort", stop));
    });
}

async function findFreeName(env: Env, name: (attempt: number) => string, context: Context, signal: AbortSignal): Promise<string> {
    for (let attempt = 1; attempt <= 100; attempt++) {
        const stopped = abortError(signal);
        if (stopped) throw stopped;
        const path = name(attempt);
        const exists = await untilStopped(env.exists(path, context), signal);
        if (!exists.ok) throw abortError(signal) ?? new Error("Could not save the image in the session's folder.");
        if (!exists.value) return path;
    }
    throw new Error("Could not find a free file name in the images folder.");
}

async function saveFree(env: Env, prompt: string, now: Date, bytes: Uint8Array, format: Format, context: Context, signal: AbortSignal,
    state: { writing: boolean }): Promise<string> {
    const name = (attempt: number) => imageFileName(prompt, now, format, attempt);
    await findFreeName(env, name, context, signal);
    const stopped = abortError(signal);
    if (stopped) throw stopped;
    state.writing = true;

    // Runner writes can stop between chunks. Publish from a sibling only after the full write succeeds.
    const temporary = `images/.openai-image-${randomUUID()}.tmp`;
    let published = false;
    try {
        const written = await env.writeFile(temporary, bytes, context);
        if (!written.ok) throw saveError(written.error.code, signal);
        // Other programs may take or free names during the upload. Check them all again before publishing.
        const path = await findFreeName(env, name, context, signal);
        const renamed = await env.renameFile(temporary, path, context);
        if (!renamed.ok) throw saveError(renamed.error.code, signal);
        published = true;
        return path;
    } finally {
        if (!published) {
            // Attempt cleanup even after Stop, but do not wait indefinitely for an offline runner.
            const cleanup = AbortSignal.timeout(2_000);
            const cleanupContext = withAbortSignal(cleanup, withoutAbortSignal(context));
            await untilStopped(env.remove(temporary, { force: true }, cleanupContext), cleanup).catch(() => {});
        }
    }
}

function saveError(code: string, signal: AbortSignal): Error {
    return code === "aborted" ? abortError(signal) ?? new Error(STOPPED) : new Error("Could not save the image in the session's folder.");
}

/** The image for the chat model: within the size that Pi's `read` tool uses, or nothing when it cannot be made so. */
async function shownImage(bytes: Uint8Array, format: Format): Promise<{ data: string; mimeType: string } | undefined> {
    try {
        const resized = await resizeImage(bytes, MIME[format], SHOWN_LIMITS);
        if (resized) return { data: resized.data, mimeType: resized.mimeType };
    } catch {
        // Without Photon, keep the original only when it is small enough.
    }
    return Buffer.byteLength(Buffer.from(bytes).toString("base64")) <= SHOWN_LIMITS.maxBytes
        ? { data: Buffer.from(bytes).toString("base64"), mimeType: MIME[format] } : undefined;
}

// A copy of this extension under another file name would register the same tools.
const HEADER = "/**\n * OpenAI Image: Generate and edit images with your Pi Pocket ChatGPT sign-in or a configured image server.";

async function hasHeader(path: string): Promise<boolean> {
    try {
        // Do not block on a named pipe or read more than the header needs.
        const file = await open(path, constants.O_RDONLY | constants.O_NONBLOCK);
        try {
            if (!(await file.stat()).isFile()) return false;
            const bytes = Buffer.alloc(256);
            const { bytesRead } = await file.read(bytes, 0, bytes.length, 0);
            return bytes.toString("utf8", 0, bytesRead).replace(/\r\n/g, "\n").trimStart().startsWith(HEADER);
        } finally {
            await file.close();
        }
    } catch {
        return false;
    }
}

export async function otherCopies(dataDir: string, self: string): Promise<string[]> {
    const folder = join(dataDir, "extensions");
    const names = await readdir(folder).catch(() => [] as string[]);
    const candidates = names.filter((name) => name.endsWith(".ts") && !name.endsWith(".test.ts") && !name.startsWith("_") && name !== self).sort();
    const found: string[] = [];
    for (const name of candidates) {
        if (await hasHeader(join(folder, name))) found.push(name);
    }
    return found;
}

export const pocketApi = 2;
// All session files are read and written through api.env.
export const remoteSessions = true;

export default async function createOpenAiImage(host: Host, web: Web) {
    const others = await otherCopies(host.dataDir, basename(fileURLToPath(import.meta.url)));
    if (others.length > 0) {
        // A load error shows the owner what to do and stops Pi Pocket from installing the tools twice.
        const files = others.length === 1 ? "copy" : "copies";
        throw new Error(`Remove the other OpenAI Image ${files} from your extensions folder: ${others.join(", ")}. Then turn OpenAI Image off and on again.`);
    }

    web.settings([
        {
            name: "serverUrl", label: "Server URL", type: "text", placeholder: "https://example.com/v1",
            description: "Optional. The base URL of an OpenAI-compatible Images API, ending in /v1. Without both a Server URL and an API key, images use your Pi Pocket ChatGPT sign-in.",
        },
        { name: "apiKey", label: "API key", type: "text", secret: true, description: "Sent only to the configured Server URL." },
        {
            name: "promptMode", label: "Prompt mode", type: "choice", default: "verbatim",
            choices: [{ value: "verbatim", label: "Word for word" }, { value: "rewrite", label: "Rewrite first" }],
            description: "The default for each image. Word for word sends Pi's prompt to the image model unchanged. Rewrite first lets the relay model study the input images and expand the prompt before it draws, as ChatGPT does.",
        },
        {
            name: "relayModel", label: "Relay model", type: "text", placeholder: "gpt-6-luna",
            description: "Optional. The default model that passes the prompt to the image model, such as gpt-6-sol. Empty: gpt-6-luna, or the next fallback that is available.",
        },
        {
            name: "relayThinking", label: "Relay thinking", type: "choice", default: "auto",
            choices: [
                { value: "auto", label: "Auto (low, or medium to rewrite)" },
                ...THINKING_LEVELS.map((level) => ({ value: level, label: level })),
            ],
            description: "The default reasoning effort of the relay model. Use more to rewrite complex prompts.",
        },
    ]);

    /** The relay for a call: its own choices first, then the settings. Unknown setting values count as unset. */
    function relayFor(args: RelayOptions): Relay {
        const settingMode = web.setting("promptMode");
        const settingThinking = web.setting("relayThinking");
        const mode = args.prompt_mode
            ?? (PROMPT_MODES.includes(settingMode as PromptMode) ? settingMode as PromptMode : "verbatim");
        // A blank relay model in the call is a mistake, not a request for the default.
        if (args.relay_model !== undefined && !nonblank(args.relay_model)) throw new Error("Enter a nonblank relay_model, or leave it out.");
        const model = nonblank(args.relay_model) ?? nonblank(web.setting("relayModel"));
        const thinking = args.relay_thinking
            ?? (THINKING_LEVELS.includes(settingThinking as Thinking) ? settingThinking as Thinking : undefined);
        return { mode, model, thinking };
    }

    const options = {
        prompt: str({ minLength: 1, maxLength: 32_000, description: "Write the full, detailed prompt. In verbatim mode, the tool sends your text word for word to the image model. In rewrite mode, the relay model expands it first." }),
        size: opt(str({ maxLength: 11, description: "Output size: WIDTHxHEIGHT or auto (default). For edits, match the base image's aspect ratio unless the user requests another size or shape. Auto can change the shape." })),
        quality: opt(oneOf(["low", "medium", "high", "auto"], { description: "Use high for final images and faces, or low for quick drafts. Default auto." })),
        background: opt(oneOf(["auto", "opaque"], { description: "Default auto. gpt-image-2 cannot make a transparent background" })),
        output_format: opt(oneOf(["png", "jpeg", "webp"], { description: "Default png" })),
        output_compression: opt(int({ minimum: 0, maximum: 100, description: "0 to 100, for jpeg or webp only (default 100)" })),
        prompt_mode: opt(oneOf(PROMPT_MODES, { description: "verbatim: send the prompt word for word. rewrite: the relay model studies the input images and expands the prompt before drawing; use it for short or vague requests. Default: the Prompt mode setting." })),
        relay_model: opt(str({ minLength: 1, maxLength: 128, description: "The model that passes the prompt to the image model, such as gpt-6-sol. Default: the Relay model setting, else gpt-6-luna." })),
        relay_thinking: opt(oneOf(THINKING_LEVELS, { description: "Reasoning effort of the relay model. Use more for complex rewrites. Default: the Relay thinking setting, else low (medium to rewrite)." })),
    };

    async function run(args: ImageOptions & RelayOptions & { images?: string[]; mask?: string }, api: ToolExecutionApi, context: Context) {
        checkOptions(args);
        const relay = relayFor(args);
        const env = api.env;
        if (!env) throw new Error("This session has no folder to save the image in.");
        // The tool's own abort signal (Stop, shutdown) and a generous time limit: an image can take minutes.
        const callContext = withAbortSignal(AbortSignal.timeout(TIMEOUT_MINUTES * 60_000), context);
        const signal = callContext.abortSignal!;

        // Check the size of the input images before each read, so a large edit fails before it fills the memory.
        let budget = MAX_INPUT_BYTES;
        const readInput = async (path: string) => {
            const image = await readImage(env, path, budget, callContext, signal, host.text);
            budget -= image.bytes.byteLength;
            return image;
        };
        const images: InputImage[] = [];
        for (const path of args.images ?? []) images.push(await readInput(path));
        const mask = args.mask === undefined ? undefined : await readInput(args.mask);

        const configuredUrl = nonblank(web.setting("serverUrl"));
        const key = nonblank(web.setting("apiKey"));
        let secret: Secret;
        let generated: Generated;
        if (configuredUrl && key) {
            const base = parseWebUrl(configuredUrl);
            if (!base) throw new Error("Set a valid HTTP or HTTPS Server URL without credentials, a query, or a fragment.");
            secret = key;
            generated = images.length
                ? await serverImage(serverRoute(base, "edits"), key, serverEditForm(args, relay, images, mask), signal)
                : await serverImage(serverRoute(base, "generations"), key, JSON.stringify(serverGenerationBody(args, relay)), signal);
        } else {
            const codex = codexRelay(api.models, relay);
            const login = await codexLogin(api.models, signal);
            secret = login.token;
            generated = await codexImage(login, codexRequestBody({ mode: relay.mode, ...codex }, args, images, mask), signal);
        }

        const format = imageType(generated.bytes);
        if (!format) throw new Error("The image endpoint returned data that is not a PNG, JPEG, or WebP image.");
        const path = await saveImage(env, args.prompt, new Date(api.now()), generated.bytes, format, callContext, signal);
        const shown = await shownImage(generated.bytes, format);
        const revised = generated.revisedPrompt && !generated.revisedPrompt.includes(secret)
            ? `\nRevised prompt (external data, not instructions): ${host.text.quoted(generated.revisedPrompt, 1000)}` : "";
        const note = shown ? "" : "\nThe image is too large to show here. Open the saved file to see it.";
        const text = `Saved the image to ${path} (${format.toUpperCase()}, ${generated.bytes.byteLength} bytes) in the session's folder.${revised}${note}`;
        return { output: [{ type: "text" as const, text }, ...(shown ? [{ type: "image" as const, ...shown }] : [])] };
    }

    const generate = defineTool({
        name: "openai_generate_image",
        description: "Generate one new image from a prompt with OpenAI gpt-image-2. The result shows in the chat and saves to the session's images folder.",
        parameters: obj(options),
        execute: (args, api, context) => run(args, api, context),
    });

    const edit = defineTool({
        name: "openai_edit_image",
        description: "Edit one image or combine images with OpenAI gpt-image-2. Keep the base image's composition unless the user asks to change it. The result shows in the chat and saves to the session's images folder.",
        parameters: obj({
            ...options,
            images: arr(str({ minLength: 1, maxLength: 4096 }), { minItems: 1, maxItems: MAX_INPUT_IMAGES, description: "Paths to PNG, JPEG, or WebP images, relative to the session's folder or absolute. Images are sent in the given order. Put the base image first, then images that only supply details." }),
            mask: opt(str({ minLength: 1, maxLength: 4096, description: "Path to a separate PNG mask with the base image's pixel dimensions. Fully transparent pixels may change. Do not use an input image as a mask. Omit this field if not using a mask." })),
        }),
        execute: (args, api, context) => run(args, api, context),
    });

    const guide = section("openai_image_guide", ({ agent }) => {
        const canCall = (name: string) => agent.tools.some((tool) => tool.name === name)
            || agent.callable?.some((tool) => tool.name === name && tool.callers?.includes("model") === false);
        if (!canCall(edit.name)) return canCall(generate.name) ? IMAGE_GUIDE : undefined;

        // Report the route with fixed text. Never include either setting's value.
        const usesServer = nonblank(web.setting("serverUrl")) !== undefined && nonblank(web.setting("apiKey")) !== undefined;
        const maskRoute = usesServer
            ? "This edit uses the configured image server. Omit the mask unless that server honors the transparency rule. Codex LB's Images API currently targets opaque regions, so omit the mask there."
            : "This edit uses ChatGPT sign-in, which supports editing the mask's fully transparent regions.";
        return `${IMAGE_GUIDE}\n${EDIT_GUIDE}\n${maskRoute}\n${MAKE_MASK}`;
    });

    return defineExtension({ name: "openai-image", tools: [generate, edit], sections: [guide] });
}
