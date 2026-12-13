import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { copyFile, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { deflateSync } from "node:zlib";
import { BACKGROUND_CONTEXT, withAbortSignal } from "@earendil-works/chord/context";
import type { AuthResult } from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { PromptInput, ToolExecutionApi, ToolRegistration } from "@earendil-works/pi-durable";
import { NodeExecutionEnv } from "@earendil-works/pi-durable/env/node";
import type { Host, Web } from "./_pocket.d.ts";
import createOpenAiImage, { codexRelay, imageFileName, remoteSessions, sizeProblem } from "./openai-image.ts";

const CODEX_URL = "https://chatgpt.com/backend-api/codex/responses";
const SERVER_URL = "https://images.example/v1";
const SERVER_KEY = "test-server-key";
const ACCOUNT_ID = "test-account-id";
const CLAIM = Buffer.from(JSON.stringify({ "https://api.openai.com/auth": { chatgpt_account_id: ACCOUNT_ID } })).toString("base64url");
const TOKEN = `test-header.${CLAIM}.test-signature`;
const LOGIN = { source: "OAuth", auth: { apiKey: TOKEN } };
const NOW = Date.UTC(2026, 11, 9, 18, 30, 5);
const INSTRUCTIONS = "You are an image generator. When asked, you MUST call the image_generation tool exactly once and return only that tool call. Do not produce any additional text output. Mirror the user's request verbatim into the tool's prompt argument.";
// Pi's ChatGPT models in the tests. The first Codex LB default, gpt-6-luna, is missing, so the default relay is gpt-5.6-luna.
// The thinking maps are Pi's own for these models.
const CODEX_MODELS: Record<string, object> = {
    "gpt-5.6-luna": { id: "gpt-5.6-luna", reasoning: true, thinkingLevelMap: { xhigh: "xhigh", max: "max", minimal: "low" } },
    "gpt-6-sol": { id: "gpt-6-sol", reasoning: true, thinkingLevelMap: { off: "none", minimal: "low", low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" } },
    "gpt-6-astra": { id: "gpt-6-astra", reasoning: true, thinkingLevelMap: { off: null, minimal: "low", low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" } },
    plain: { id: "plain", reasoning: true },
    "medium-only": { id: "medium-only", reasoning: true, thinkingLevelMap: { off: null, minimal: null, low: null, high: null } },
    "no-reasoning": { id: "no-reasoning", reasoning: false },
};
const MASK_HINT = "\n\n(The final attached image is a mask: only modify the regions where the mask is fully transparent, and keep the rest unchanged.)";

function crc32(bytes: Buffer): number {
    let crc = ~0;
    for (const byte of bytes) {
        crc ^= byte;
        for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ (0xedb88320 & -(crc & 1));
    }
    return ~crc >>> 0;
}

/** A real PNG of one color, so Pi's image resizer can decode it. */
function png(width = 2, height = 2, rgb = [255, 0, 0]): Buffer {
    const chunk = (type: string, data: Buffer) => {
        const body = Buffer.concat([Buffer.from(type, "latin1"), data]);
        const size = Buffer.alloc(4);
        size.writeUInt32BE(data.length);
        const crc = Buffer.alloc(4);
        crc.writeUInt32BE(crc32(body));
        return Buffer.concat([size, body, crc]);
    };
    const header = Buffer.alloc(13);
    header.writeUInt32BE(width, 0);
    header.writeUInt32BE(height, 4);
    header.set([8, 2, 0, 0, 0], 8);
    const row = Buffer.concat([Buffer.from([0]), ...Array.from({ length: width }, () => Buffer.from(rgb))]);
    const pixels = deflateSync(Buffer.concat(Array.from({ length: height }, () => row)));
    return Buffer.concat([Buffer.from("\x89PNG\r\n\x1a\n", "latin1"), chunk("IHDR", header), chunk("IDAT", pixels), chunk("IEND", Buffer.alloc(0))]);
}

const RESULT = png(4, 4, [0, 128, 255]);
const RESULT_B64 = RESULT.toString("base64");

function sse(events: readonly object[]): Response {
    const text = events.map((event) => `event: ${(event as { type: string }).type}\ndata: ${JSON.stringify(event)}\n\n`).join("");
    return new Response(text, { headers: { "content-type": "text/event-stream" } });
}

function codexImage(extra: object = {}) {
    return sse([
        { type: "response.created", response: { id: "resp_1" } },
        { type: "response.output_item.done", output_index: 0, item: { type: "image_generation_call", status: "completed", result: RESULT_B64, revised_prompt: "A red fox", ...extra } },
        { type: "response.completed", response: { id: "resp_1", tool_usage: { image_gen: { input_tokens: 1, output_tokens: 2 } } } },
    ]);
}

async function fixture(t: TestContext, settings: Record<string, string> = {}, getLogin: () => Promise<AuthResult | undefined> = async () => LOGIN) {
    const dataDir = await mkdtemp(join(tmpdir(), "openai-image-data-"));
    const cwd = await mkdtemp(join(tmpdir(), "openai-image-cwd-"));
    t.after(() => Promise.all([rm(dataDir, { recursive: true, force: true }), rm(cwd, { recursive: true, force: true })]));
    await mkdir(join(dataDir, "extensions"));
    const host: Pick<Host, "dataDir" | "text"> = {
        dataDir,
        text: { quoted: (text, limit) => JSON.stringify(text.slice(0, limit)), defang: (text) => text },
    };
    const fields: Parameters<Web["settings"]>[0][] = [];
    const web: Pick<Web, "settings" | "setting"> = {
        settings: (value) => { fields.push(value); },
        setting: (name) => settings[name],
    };
    const authCalls: unknown[] = [];
    const models = {
        async getAuth(provider: string) {
            authCalls.push(provider);
            return getLogin();
        },
        getModel: (provider: string, id: string) => provider === "openai-codex" ? CODEX_MODELS[id] : undefined,
    } as unknown as ToolExecutionApi["models"];
    const api = { models, env: new NodeExecutionEnv({ cwd }), now: () => NOW } as unknown as ToolExecutionApi;
    const load = () => createOpenAiImage(host as Host, web as Web);
    async function tool(name: string): Promise<ToolRegistration> {
        const found = (await load()).tools?.find((candidate) => candidate.name === name);
        assert.ok(found);
        return found;
    }
    async function call(name: string, args: object, context = BACKGROUND_CONTEXT) {
        const result = await (await tool(name)).execute(args, api, context);
        assert.ok("output" in result && Array.isArray(result.output));
        const text = result.output.flatMap((part) => part.type === "text" ? [part.text] : []).join("\n");
        const images = result.output.filter((part) => part.type === "image");
        return { text, images, output: result.output };
    }
    return { dataDir, cwd, settings, fields, authCalls, load, call };
}

function capture(t: TestContext, reply: (request: Request) => Response | Promise<Response>) {
    const requests: Request[] = [];
    const fetch = t.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        requests.push(request);
        return reply(request);
    });
    return { requests, fetch };
}

test("opts into Pi Pocket runner sessions", () => {
    assert.equal(remoteSessions, true);
});

test("registers the two tools and the server settings", async (t) => {
    const { load, fields } = await fixture(t);
    const extension = await load();
    assert.equal(extension.name, "openai-image");
    assert.deepEqual(extension.tools?.map((tool) => tool.name), ["openai_generate_image", "openai_edit_image"]);
    assert.deepEqual(fields.flat().map((field) => [field.name, field.type, "secret" in field && field.secret === true]), [
        ["serverUrl", "text", false],
        ["apiKey", "text", true],
        ["promptMode", "choice", false],
        ["relayModel", "text", false],
        ["relayThinking", "choice", false],
    ]);
    const choices = (name: string) => fields.flat().flatMap((field) => field.name === name && field.type === "choice" ? field.choices.map((choice) => choice.value) : []);
    assert.deepEqual(choices("promptMode"), ["verbatim", "rewrite"]);
    assert.deepEqual(choices("relayThinking"), ["auto", "none", "minimal", "low", "medium", "high", "xhigh", "max"]);
});

test("describes how to prompt and call both image tools", async (t) => {
    const { load } = await fixture(t);
    const [generate, edit] = (await load()).tools ?? [];
    assert.ok(generate && edit);
    assert.match(generate.description, /Generate one new image/);
    assert.match(edit.description, /Edit one image or combine images/);

    const descriptions = (tool: ToolRegistration) => (tool.parameters as { properties: Record<string, { description: string }> }).properties;
    for (const tool of [generate, edit]) {
        const { prompt, size, quality } = descriptions(tool);
        assert.match(prompt.description, /full, detailed prompt\. In verbatim mode.*word for word.*In rewrite mode, the relay model expands it first/);
        const { prompt_mode, relay_model, relay_thinking } = descriptions(tool);
        assert.match(prompt_mode.description, /verbatim: send the prompt word for word\. rewrite: the relay model studies the input images/);
        assert.match(relay_model.description, /Default: the Relay model setting, else gpt-6-luna/);
        assert.match(relay_thinking.description, /Default: the Relay thinking setting, else low \(medium to rewrite\)/);
        assert.match(size.description, /base image's aspect ratio unless the user requests another size or shape.*Auto can change/);
        assert.match(quality.description, /high for final images and faces.*low for quick drafts/);
    }
    const { images, mask } = descriptions(edit);
    assert.match(images.description, /given order.*base image first/);
    assert.match(mask.description, /base image's pixel dimensions.*Fully transparent pixels may change/);
    assert.match(mask.description, /Do not use an input image as a mask/);
});

test("includes the image prompt guide only for available tools, including script-only calls", async (t) => {
    const { load, settings } = await fixture(t);
    const extension = await load();
    const [generate, edit] = extension.tools ?? [];
    const [guide] = extension.sections ?? [];
    assert.ok(generate && edit && guide);
    const render = (tools: readonly ToolRegistration[], callable: readonly ToolRegistration[] = []) =>
        guide.render({ agent: { tools, callable } } as PromptInput, BACKGROUND_CONTEXT);
    assert.equal(await render([]), undefined);

    const draw = await render([generate]);
    assert.ok(draw);
    assert.match(draw, /multiples of 16.*3840 px.*3 times.*655,360 to 8,294,400/);
    assert.match(draw, /one targeted change and repeat what must stay unchanged/);
    assert.doesNotMatch(draw, /not by position alone/);

    const change = await render([edit]);
    assert.ok(change);
    assert.match(change, /Honor the requested output size or shape.*scale and round both sides.*aspect ratio/);
    assert.match(change, /what it shows and its role.*not by position alone/);
    assert.match(change, /erase only the region to edit to full transparency/);
    assert.match(change, /uses ChatGPT sign-in, which supports editing the mask's fully transparent regions/);
    assert.equal(await render([generate, edit]), change);
    assert.equal(await render([], [{ ...edit, callers: ["tools"] }]), change);

    settings.serverUrl = SERVER_URL;
    assert.equal(await render([edit]), change);
    settings.apiKey = SERVER_KEY;
    const serverEdit = await render([edit]);
    assert.ok(serverEdit);
    assert.match(serverEdit, /uses the configured image server/);
    assert.match(serverEdit, /Codex LB's Images API currently targets opaque regions, so omit the mask there/);
    assert.ok(!serverEdit.includes(SERVER_URL) && !serverEdit.includes(SERVER_KEY));
    assert.equal(await render([generate]), draw);
});

test("refuses to load while another copy is installed, even if it is off", async (t) => {
    const { dataDir, load, fields } = await fixture(t);
    const other = join(dataDir, "extensions", "openai-image-old.ts");
    await copyFile(new URL("./openai-image.ts", import.meta.url), other);
    await assert.rejects(load(), {
        message: "Remove the other OpenAI Image copy from your extensions folder: openai-image-old.ts. Then turn OpenAI Image off and on again.",
    });
    assert.deepEqual(fields, []);

    await rm(other);
    // Unrelated files, its own name, helpers, and tests do not block the load.
    await writeFile(join(dataDir, "extensions", "image-tool.ts"), "/** Another image extension. */\n");
    await copyFile(new URL("./openai-image.ts", import.meta.url), join(dataDir, "extensions", "openai-image.ts"));
    await copyFile(new URL("./openai-image.ts", import.meta.url), join(dataDir, "extensions", "openai-image.test.ts"));
    await copyFile(new URL("./openai-image.ts", import.meta.url), join(dataDir, "extensions", "_openai-image.ts"));
    await mkdir(join(dataDir, "extensions", "folder.ts"));
    assert.deepEqual((await load()).tools?.map((tool) => tool.name), ["openai_generate_image", "openai_edit_image"]);
});

test("generates with the ChatGPT sign-in exactly as Codex LB asks ChatGPT, and saves and shows the image", async (t) => {
    const { call, cwd, authCalls } = await fixture(t, { serverUrl: SERVER_URL });
    const { requests } = capture(t, () => codexImage());

    const { text, images } = await call("openai_generate_image", { prompt: "A red fox in the snow!" });
    const request = requests[0];
    assert.equal(request.url, CODEX_URL);
    assert.equal(request.method, "POST");
    assert.equal(request.redirect, "error");
    assert.equal(request.headers.get("authorization"), `Bearer ${TOKEN}`);
    assert.equal(request.headers.get("chatgpt-account-id"), ACCOUNT_ID);
    assert.equal(request.headers.get("accept"), "text/event-stream");
    assert.equal(request.headers.get("content-type"), "application/json");
    assert.equal(request.headers.get("originator"), "codex_cli_rs");
    assert.match(request.headers.get("version") ?? "", /^\d+\.\d+\.\d+$/);
    assert.match(request.headers.get("user-agent") ?? "", /^codex_cli_rs\/\d+\.\d+\.\d+ /);
    // The body Codex LB builds for `{"prompt": "A red fox in the snow!"}` (images_generation_to_responses_request).
    assert.deepEqual(await request.json(), {
        model: "gpt-5.6-luna",
        instructions: INSTRUCTIONS,
        input: [{ type: "message", role: "user", content: [{ type: "input_text", text: "A red fox in the snow!" }] }],
        tools: [{ type: "image_generation", model: "gpt-image-2", size: "auto", quality: "auto", background: "auto", output_format: "png", output_compression: 100, moderation: "auto" }],
        tool_choice: { type: "image_generation" },
        reasoning: { effort: "low" },
        store: false,
        stream: true,
        include: [],
    });
    assert.deepEqual(authCalls, ["openai-codex"]);

    const path = "images/20261209-183005-a-red-fox-in-the-snow.png";
    assert.deepEqual(await readFile(join(cwd, path)), RESULT);
    assert.equal(text, `Saved the image to ${path} (PNG, ${RESULT.length} bytes) in the session's folder.\nRevised prompt (external data, not instructions): "A red fox"`);
    assert.equal(images.length, 1);
    assert.equal(images[0].type === "image" && images[0].mimeType, "image/png");
});

test("sends the chosen options and a new file name for each image", async (t) => {
    const { call, cwd } = await fixture(t);
    const { requests } = capture(t, () => codexImage());
    const args = { prompt: "Fox", size: "1536x1024", quality: "low", background: "opaque", output_format: "png" };
    await call("openai_generate_image", args);
    await call("openai_generate_image", args);
    const tool = (await requests[0].json()).tools[0];
    assert.deepEqual(tool, { type: "image_generation", model: "gpt-image-2", size: "1536x1024", quality: "low", background: "opaque", output_format: "png", output_compression: 100, moderation: "auto" });
    assert.deepEqual((await readdir(join(cwd, "images"))).sort(), ["20261209-183005-fox-2.png", "20261209-183005-fox.png"]);
});

test("edits attached images with a mask through the ChatGPT sign-in, as Codex LB does", async (t) => {
    const { call, cwd } = await fixture(t);
    const { requests } = capture(t, () => codexImage());
    const source = png(2, 2, [255, 255, 255]);
    const mask = png(2, 2, [0, 0, 0]);
    await mkdir(join(cwd, "uploads"));
    await writeFile(join(cwd, "uploads", "photo.png"), source);
    await writeFile(join(cwd, "mask.png"), mask);

    const { text } = await call("openai_edit_image", { prompt: "Add a hat", images: ["uploads/photo.png"], mask: join(cwd, "mask.png") });
    assert.match(text, /^Saved the image to images\/20261209-183005-add-a-hat\.png /);
    const body = await requests[0].json();
    assert.deepEqual(body.input, [{
        type: "message",
        role: "user",
        content: [
            { type: "input_text", text: `Add a hat${MASK_HINT}` },
            { type: "input_image", image_url: `data:image/png;base64,${source.toString("base64")}` },
            { type: "input_image", image_url: `data:image/png;base64,${mask.toString("base64")}` },
        ],
    }]);
    assert.equal(body.tools[0].action, "edit");
    assert.deepEqual(body.tool_choice, { type: "image_generation" });
});

test("the ChatGPT sign-in uses the relay of the call, then the settings", async (t) => {
    const settings: Record<string, string> = { promptMode: "rewrite", relayModel: " gpt-6-sol ", relayThinking: "high" };
    const { call } = await fixture(t, settings);
    const { requests, fetch } = capture(t, () => codexImage());
    let instructions = "";
    const body = async (args: object) => {
        await call("openai_generate_image", { prompt: "Fox", ...args });
        const sent = await requests.at(-1)!.json();
        instructions = sent.instructions;
        return { model: sent.model, rewrite: sent.instructions.startsWith("You are an image prompt writer"), reasoning: sent.reasoning };
    };

    assert.deepEqual(await body({}), { model: "gpt-6-sol", rewrite: true, reasoning: { effort: "high" } });
    assert.deepEqual(await body({ prompt_mode: "verbatim", relay_thinking: "none" }), { model: "gpt-6-sol", rewrite: false, reasoning: { effort: "none" } });
    assert.deepEqual(await body({ relay_thinking: "minimal" }), { model: "gpt-6-sol", rewrite: true, reasoning: { effort: "low" } });
    assert.match(instructions, /Study the user's request and every attached input image.*copy any exact or quoted text word for word/);

    // Unknown setting values count as unset: verbatim, the default relay, and automatic thinking.
    Object.assign(settings, { promptMode: "bogus", relayModel: "  ", relayThinking: "auto" });
    assert.deepEqual(await body({}), { model: "gpt-5.6-luna", rewrite: false, reasoning: { effort: "low" } });
    assert.deepEqual(await body({ prompt_mode: "rewrite" }), { model: "gpt-5.6-luna", rewrite: true, reasoning: { effort: "medium" } });
    // A model that refuses "none" still takes the other levels.
    assert.deepEqual(await body({ relay_model: "gpt-6-astra", relay_thinking: "low" }), { model: "gpt-6-astra", rewrite: false, reasoning: { effort: "low" } });
    // Without a map entry, Pi's rules apply: "minimal" is never sent, "none" goes as is, and xhigh needs an entry.
    assert.deepEqual(await body({ relay_model: "gpt-5.6-luna", relay_thinking: "minimal" }), { model: "gpt-5.6-luna", rewrite: false, reasoning: { effort: "low" } });
    assert.deepEqual(await body({ relay_model: "gpt-5.6-luna", relay_thinking: "none" }), { model: "gpt-5.6-luna", rewrite: false, reasoning: { effort: "none" } });
    assert.deepEqual(await body({ relay_model: "plain", relay_thinking: "medium" }), { model: "plain", rewrite: false, reasoning: { effort: "medium" } });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", relay_model: "plain", relay_thinking: "xhigh" }),
        { message: "The relay model plain does not support the thinking level xhigh." });
    // Automatic thinking that the model refuses becomes its nearest level, and a model without reasoning gets none.
    assert.deepEqual(await body({ relay_model: "medium-only" }), { model: "medium-only", rewrite: false, reasoning: { effort: "medium" } });
    assert.deepEqual(await body({ relay_model: "no-reasoning" }), { model: "no-reasoning", rewrite: false, reasoning: undefined });

    const sent = fetch.mock.callCount();
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", relay_model: "gpt-9-unknown" }),
        { message: 'Pi\'s ChatGPT model list has no relay model "gpt-9-unknown". Choose another relay model.' });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", relay_model: "gpt-6-astra", relay_thinking: "none" }),
        { message: "The relay model gpt-6-astra does not support the thinking level none." });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", relay_model: "  " }), { message: "Enter a nonblank relay_model, or leave it out." });
    assert.equal(fetch.mock.callCount(), sent);
});

test("uses Pi's refreshed sign-in and lets Pi save it", async (t) => {
    const dir = await mkdtemp(join(tmpdir(), "openai-image-auth-"));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const authPath = join(dir, "auth.json");
    const expired = { type: "oauth", access: "expired-test-token", refresh: "test-refresh", expires: 0, accountId: ACCOUNT_ID };
    await writeFile(authPath, JSON.stringify({ "openai-codex": expired }), { mode: 0o600 });
    const runtime = await ModelRuntime.create({ authPath, modelsPath: null, refreshOnCreate: false });
    const { call } = await fixture(t, {}, () => runtime.getAuth("openai-codex"));
    const { requests } = capture(t, (request) => request.url === "https://auth.openai.com/oauth/token"
        ? Response.json({ access_token: TOKEN, refresh_token: "next-test-refresh", expires_in: 3600 })
        : codexImage());

    await call("openai_generate_image", { prompt: "Fox" });
    assert.deepEqual(requests.map((request) => request.url), ["https://auth.openai.com/oauth/token", CODEX_URL]);
    assert.equal(requests[1].headers.get("authorization"), `Bearer ${TOKEN}`);
    const saved = JSON.parse(await readFile(authPath, "utf8"))["openai-codex"];
    assert.equal(saved.access, TOKEN);
    assert.equal(saved.refresh, "next-test-refresh");
});

test("generates and edits through a configured image server with its API key", async (t) => {
    const settings = { serverUrl: ` ${SERVER_URL}/ `, apiKey: ` ${SERVER_KEY} ` };
    const { call, cwd, authCalls } = await fixture(t, settings);
    const { requests } = capture(t, () => Response.json({ created: 1, data: [{ b64_json: RESULT_B64 }] }));

    const { text } = await call("openai_generate_image", { prompt: "Fox", size: "1024x1024", quality: "high", output_format: "png" });
    assert.match(text, /^Saved the image to images\/20261209-183005-fox\.png \(PNG, \d+ bytes\) in the session's folder\.$/);
    const generation = requests[0];
    assert.equal(generation.url, `${SERVER_URL}/images/generations`);
    assert.equal(generation.redirect, "error");
    assert.equal(generation.headers.get("authorization"), `Bearer ${SERVER_KEY}`);
    assert.equal(generation.headers.get("content-type"), "application/json");
    assert.equal(generation.headers.has("chatgpt-account-id"), false);
    assert.deepEqual(await generation.json(), { model: "gpt-image-2", prompt: "Fox", n: 1, size: "1024x1024", quality: "high", output_format: "png" });

    await writeFile(join(cwd, "a.png"), png());
    await writeFile(join(cwd, "b.png"), png(2, 2, [0, 255, 0]));
    await writeFile(join(cwd, "m.png"), png(2, 2, [0, 0, 0]));
    await call("openai_edit_image", { prompt: "Merge", images: ["a.png", "b.png"], mask: "m.png", output_format: "webp", output_compression: 80 });
    const edit = requests[1];
    assert.equal(edit.url, `${SERVER_URL}/images/edits`);
    assert.equal(edit.headers.get("authorization"), `Bearer ${SERVER_KEY}`);
    assert.match(edit.headers.get("content-type") ?? "", /^multipart\/form-data; boundary=/);
    const form = await edit.formData();
    assert.deepEqual([...form.keys()], ["model", "prompt", "n", "output_format", "output_compression", "image[]", "image[]", "mask"]);
    assert.equal(form.get("model"), "gpt-image-2");
    assert.equal(form.get("output_compression"), "80");
    const parts = form.getAll("image[]") as File[];
    assert.deepEqual(parts.map((part) => [part.name, part.type]), [["a.png", "image/png"], ["b.png", "image/png"]]);
    assert.deepEqual(Buffer.from(await parts[0].arrayBuffer()), png());
    assert.equal((form.get("mask") as File).type, "image/png");

    await call("openai_edit_image", { prompt: "One", images: ["a.png"] });
    assert.deepEqual([...(await requests[2].formData()).keys()], ["model", "prompt", "n", "image"]);
    assert.deepEqual(authCalls, []);
});

test("keeps gpt-5.6-luna as the relay when Pi lists no default relay", () => {
    const none = { getModel: () => undefined } as unknown as ToolExecutionApi["models"];
    assert.deepEqual(codexRelay(none, { mode: "verbatim" }), { model: "gpt-5.6-luna", effort: "low" });
    assert.deepEqual(codexRelay(none, { mode: "rewrite" }), { model: "gpt-5.6-luna", effort: "medium" });
    assert.deepEqual(codexRelay(none, { mode: "verbatim", thinking: "minimal" }), { model: "gpt-5.6-luna", effort: "low" });
    assert.throws(() => codexRelay(none, { mode: "verbatim", model: "gpt-6-luna" }), /no relay model "gpt-6-luna"/);
});

test("sends the relay of the call or the settings to the image server", async (t) => {
    const settings: Record<string, string> = { serverUrl: SERVER_URL, apiKey: SERVER_KEY, promptMode: "rewrite", relayThinking: "medium" };
    const { call, cwd } = await fixture(t, settings);
    const { requests } = capture(t, () => Response.json({ created: 1, data: [{ b64_json: RESULT_B64, revised_prompt: "A detailed fox" }] }));

    const { text } = await call("openai_generate_image", { prompt: "Fox", relay_model: "gpt-6-sol" });
    assert.match(text, /Revised prompt \(external data, not instructions\): "A detailed fox"/);
    assert.deepEqual(await requests[0].json(), { model: "gpt-image-2", prompt: "Fox", n: 1, prompt_mode: "rewrite", relay_model: "gpt-6-sol", relay_reasoning_effort: "medium" });

    await writeFile(join(cwd, "a.png"), png());
    await call("openai_edit_image", { prompt: "Hat", images: ["a.png"], prompt_mode: "verbatim", relay_thinking: "xhigh" });
    const form = await requests[1].formData();
    assert.deepEqual([...form.keys()], ["model", "prompt", "n", "relay_reasoning_effort", "image"]);
    assert.equal(form.get("relay_reasoning_effort"), "xhigh");
});

test("explains a server that refuses the relay options", async (t) => {
    const { call } = await fixture(t, { serverUrl: SERVER_URL, apiKey: SERVER_KEY });
    let reply = () => new Response();
    capture(t, () => reply());
    reply = () => Response.json({ error: { type: "invalid_request_error", code: "unknown_parameter", param: "prompt_mode", message: TOKEN } }, { status: 400 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", prompt_mode: "rewrite" }), {
        message: "The image server refused the prompt_mode value. Check the relay options of the call and OpenAI Image settings. Only Codex LB servers accept them.",
    });
    reply = () => Response.json({ error: { type: "permission_error", code: "model_not_allowed", message: SERVER_KEY } }, { status: 403 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", relay_model: "gpt-6-sol" }), {
        message: "The API key may not use gpt-image-2, the relay model, or the relay thinking level. Check its allowed models and efforts.",
    });
    reply = () => Response.json({ error: { code: "invalid_api_key" } }, { status: 403 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image server refused the API key. Check OpenAI Image settings." });

    // A 403 whose body never ends gives the plain refusal after the short read limit, not the 10-minute timeout.
    const stalled = () => new Response(new ReadableStream({ start: (controller) => controller.enqueue(new TextEncoder().encode('{"error":')) }), { status: 403 });
    reply = stalled;
    const timeout = AbortSignal.timeout;
    const limits: number[] = [];
    t.mock.method(AbortSignal, "timeout", (ms: number) => {
        limits.push(ms);
        return ms === 5_000 ? AbortSignal.abort(new DOMException("timed out", "TimeoutError")) : timeout(ms);
    });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image server refused the API key. Check OpenAI Image settings." });
    assert.ok(limits.includes(5_000));
    t.mock.restoreAll();
});

test("reports a ChatGPT 403 at once without reading its body", { timeout: 10_000 }, async (t) => {
    const { call } = await fixture(t);
    // The body never arrives: a send that waited for it would hang until the test timeout.
    capture(t, () => new Response(new ReadableStream({ pull: () => new Promise(() => {}) }), { status: 403 }));
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: /^Could not use the ChatGPT sign-in\. Sign in again/ });
});

test("validates the options like Codex LB before it sends anything", async (t) => {
    const { call } = await fixture(t);
    const { fetch } = capture(t, () => assert.fail("must not send a request"));
    for (const [size, message] of [
        ["1000x1000", /multiples of 16/],
        ["4096x1024", /more than 3840/],
        ["3072x1024", null],
        ["3200x1024", /3 times/],
        ["512x512", /655,360 to 8,294,400/],
        ["square", /auto or WIDTHxHEIGHT/],
        ["0x1024", /more than 0/],
    ] as const) {
        if (message === null) assert.equal(sizeProblem(size), undefined);
        else await assert.rejects(call("openai_generate_image", { prompt: "Fox", size }), message);
    }
    for (const size of ["auto", "1024x1024", "1536x1024", "1024x1536", "2048x2048", "3840x2160", "2160x3840"]) {
        assert.equal(sizeProblem(size), undefined, size);
    }
    await assert.rejects(call("openai_generate_image", { prompt: "Fox", output_compression: 50 }), /jpeg or webp/);
    await assert.rejects(call("openai_generate_image", { prompt: "   " }), /nonblank prompt/);
    assert.equal(fetch.mock.callCount(), 0);
});

test("refuses input files that are missing or not images", async (t) => {
    const { call, cwd } = await fixture(t);
    const { fetch } = capture(t, () => assert.fail("must not send a request"));
    await writeFile(join(cwd, "notes.txt"), "not an image");
    await assert.rejects(call("openai_edit_image", { prompt: "Edit", images: ["missing.png"] }), { message: 'Could not read the image "missing.png".' });
    await assert.rejects(call("openai_edit_image", { prompt: "Edit", images: ["notes.txt"] }), { message: '"notes.txt" is not a PNG, JPEG, or WebP image.' });
    await assert.rejects(call("openai_edit_image", { prompt: "Edit", images: ["."] }), { message: '"." is not a file.' });
    assert.equal(fetch.mock.callCount(), 0);
});

test("gives setup steps without a sign-in or a complete server setting", async (t) => {
    const { fetch } = capture(t, () => assert.fail("must not send a request"));
    const expected = { message: "Sign in to ChatGPT in Pi Pocket (Menu → Providers), or set a Server URL and API key in OpenAI Image settings." };
    await assert.rejects((await fixture(t, {}, async () => undefined)).call("openai_generate_image", { prompt: "Fox" }), expected);
    const keyOnly = await fixture(t, { apiKey: SERVER_KEY }, async () => ({ source: "API key", auth: { apiKey: TOKEN } }));
    await assert.rejects(keyOnly.call("openai_generate_image", { prompt: "Fox" }), expected);
    for (const getLogin of [async () => { throw new Error(`Cannot refresh ${TOKEN}`); }, async () => ({ source: "OAuth", auth: { apiKey: "not-a-jwt" } })]) {
        await assert.rejects((await fixture(t, {}, getLogin)).call("openai_generate_image", { prompt: "Fox" }), {
            message: "Could not use the ChatGPT sign-in. Sign in again in Pi Pocket (Menu → Providers).",
        });
    }
    const badUrl = await fixture(t, { serverUrl: `https://user:${SERVER_KEY}@images.example/v1`, apiKey: SERVER_KEY });
    await assert.rejects(badUrl.call("openai_generate_image", { prompt: "Fox" }), /valid HTTP or HTTPS Server URL/);
    assert.equal(fetch.mock.callCount(), 0);
});

test("maps HTTP errors to plain English without showing the response text", async (t) => {
    const { call } = await fixture(t);
    let reply = () => new Response();
    capture(t, () => reply());
    const json = (status: number, body: object, headers: Record<string, string> = {}) => () =>
        new Response(JSON.stringify(body).replace("}", `,"leak":"${TOKEN}"}`), { status, headers });
    const cases = [
        [() => new Response(TOKEN, { status: 401 }), /^Could not use the ChatGPT sign-in\. Sign in again/],
        [() => new Response(TOKEN, { status: 403 }), /^Could not use the ChatGPT sign-in\. Sign in again/],
        [json(429, { error: { type: "usage_limit_reached", message: TOKEN, resets_in_seconds: 5400 } }), /^The image limit of your plan or account is used up\. It resets in about 90 minutes\.$/],
        [json(429, { detail: { code: "rate_limit_exceeded", message: TOKEN } }, { "retry-after": "30" }), /^Image generation is rate limited\. Try again in about 30 seconds\.$/],
        [json(429, { error: { message: TOKEN } }), /^Image generation is rate limited\. Try again later\.$/],
        [json(400, { error: { code: "content_policy_violation", message: TOKEN } }), /^OpenAI refused this image request under its content policy/],
        [json(400, { error: { code: "invalid_value", message: TOKEN } }), /^The image service refused the request as invalid\./],
        [json(400, { error: { code: "sk_reflected_key_value", type: "sk_reflected_key_value" } }), /^Image generation failed\. Try again\.$/],
        [() => new Response(TOKEN, { status: 504 }), /^Image generation timed out after 10 minutes/],
        [() => new Response(TOKEN, { status: 500 }), /^The image endpoint returned HTTP 500\.$/],
    ] as const;
    for (const [next, expected] of cases) {
        reply = next;
        await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), (error: Error) => expected.test(error.message) && !error.message.includes(TOKEN));
    }
});

test("reports failures inside the ChatGPT stream", async (t) => {
    const { call } = await fixture(t);
    let reply = () => new Response();
    capture(t, () => reply());
    const cases = [
        [[{ type: "response.output_item.done", item: { type: "image_generation_call", status: "failed", error: { code: "moderation_blocked", message: TOKEN } } }], /content policy/],
        [[{ type: "response.failed", response: { error: { code: "usage_limit_reached", message: TOKEN, resets_at: Math.floor(Date.now() / 1000) + 7200 } } }], /used up\. It resets in about 2 hours\.$/],
        [[{ type: "error", error: { code: "server_error", message: TOKEN } }], /^Image generation failed\. Try again\.$/],
        [[{ type: "response.incomplete", response: {} }], /stopped before the image was made/],
        [[{ type: "response.completed", response: {} }], /returned no image/],
        [[{ type: "response.output_item.done", item: { type: "image_generation_call", status: "completed", result: Buffer.from(`not an image ${TOKEN}`).toString("base64") } }, { type: "response.completed", response: {} }], /not a PNG, JPEG, or WebP/],
    ] as const;
    for (const [events, expected] of cases) {
        reply = () => sse(events);
        await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), (error: Error) => expected.test(error.message) && !error.message.includes(TOKEN));
    }
});

test("reports server errors and refused keys without falling back to ChatGPT", async (t) => {
    const { call, authCalls } = await fixture(t, { serverUrl: SERVER_URL, apiKey: SERVER_KEY });
    let reply = () => new Response();
    const { fetch } = capture(t, () => reply());
    reply = () => new Response(SERVER_KEY, { status: 401 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image server refused the API key. Check OpenAI Image settings." });
    reply = () => Response.json({ error: { code: "insufficient_quota", message: SERVER_KEY } }, { status: 429 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image limit of your plan or account is used up." });
    reply = () => Response.json({ data: [] });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image server returned no image." });
    reply = () => new Response(`<html>${SERVER_KEY}</html>`);
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "The image server did not return valid JSON." });
    // An error code that only looks like a code (here the key itself) is never shown.
    reply = () => Response.json({ error: { code: SERVER_KEY, type: SERVER_KEY } }, { status: 400 });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: "Image generation failed. Try again." });
    assert.equal(fetch.mock.callCount(), 5);
    assert.deepEqual(authCalls, []);
});

test("stops when the tool call is stopped, and times out after the limit", async (t) => {
    const { call, cwd } = await fixture(t);
    // The request hangs until it is aborted; `abort` stops it once it is sent.
    let abort = () => {};
    capture(t, (request) => new Promise((_resolve, reject) => {
        request.signal.addEventListener("abort", () => reject(request.signal.reason));
        abort();
    }));
    const stop = new AbortController();
    abort = () => stop.abort();
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT)), {
        message: "The image request was stopped.",
    });

    const timer = new AbortController();
    t.mock.method(AbortSignal, "timeout", (ms: number) => {
        assert.equal(ms, 600_000);
        return timer.signal;
    });
    abort = () => timer.abort(new DOMException("timed out", "TimeoutError"));
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), { message: /^Image generation timed out after 10 minutes\./ });
    t.mock.restoreAll();

    // A stop while the body of an error arrives is a stop, not the error.
    const late = new AbortController();
    capture(t, () => new Response(new ReadableStream({
        start(controller) {
            controller.enqueue(new TextEncoder().encode('{"error":'));
            setImmediate(() => late.abort());
        },
    }), { status: 429 }));
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(late.signal, BACKGROUND_CONTEXT)), {
        message: "The image request was stopped.",
    });
    await assert.rejects(readdir(join(cwd, "images")), { code: "ENOENT" });
});

test("never puts the token, the key, or image data in the text", async (t) => {
    const reflected = await fixture(t);
    capture(t, () => codexImage({ revised_prompt: `Fox ${TOKEN}` }));
    const result = await reflected.call("openai_generate_image", { prompt: "Fox" });
    assert.equal(result.text.includes(TOKEN), false);
    assert.equal(result.text.includes(RESULT_B64.slice(0, 40)), false);
    assert.doesNotMatch(result.text, /Revised prompt/);
    assert.equal(JSON.stringify(result.output).includes(TOKEN), false);

    t.mock.restoreAll();
    const server = await fixture(t, { serverUrl: SERVER_URL, apiKey: SERVER_KEY });
    capture(t, () => Response.json({ data: [{ b64_json: RESULT_B64, revised_prompt: `Fox ${SERVER_KEY}` }] }));
    const fromServer = await server.call("openai_generate_image", { prompt: "Fox" });
    assert.equal(JSON.stringify(fromServer.output).includes(SERVER_KEY), false);
    assert.equal(fromServer.text.includes(RESULT_B64.slice(0, 40)), false);
});

test("keeps the configured host when it adds the route", async (t) => {
    const { call } = await fixture(t, { serverUrl: "https://images.example//other.example/v1", apiKey: SERVER_KEY });
    const { requests } = capture(t, () => Response.json({ data: [{ b64_json: RESULT_B64 }] }));
    await call("openai_generate_image", { prompt: "Fox" });
    const url = new URL(requests[0].url);
    assert.equal(url.host, "images.example");
    assert.equal(url.pathname, "//other.example/v1/images/generations");
});

test("stops reading input images when they pass 50 MB together", async (t) => {
    const { call, cwd } = await fixture(t);
    const { fetch } = capture(t, () => assert.fail("must not send a request"));
    const big = Buffer.concat([png(), Buffer.alloc(30_000_000)]);
    await writeFile(join(cwd, "a.png"), big);
    await writeFile(join(cwd, "b.png"), big);
    const reads = t.mock.method(NodeExecutionEnv.prototype, "readBinaryFile");
    await assert.rejects(call("openai_edit_image", { prompt: "Merge", images: ["a.png", "b.png", "b.png"] }), {
        message: "The input images are larger than 50 MB together.",
    });
    assert.equal(reads.mock.callCount(), 1);
    assert.equal(fetch.mock.callCount(), 0);
});

test("parallel calls in the same second save to different files", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    const results = await Promise.all([1, 2, 3].map(() => call("openai_generate_image", { prompt: "Fox" })));
    const paths = results.map((result) => /^Saved the image to (\S+) /.exec(result.text)?.[1]);
    assert.equal(new Set(paths).size, 3);
    assert.deepEqual((await readdir(join(cwd, "images"))).sort(), ["20261209-183005-fox-2.png", "20261209-183005-fox-3.png", "20261209-183005-fox.png"]);
});

test("a call stopped while it waits for its turn to save ends at once and saves nothing", async (t) => {
    const { call, cwd } = await fixture(t);
    const { requests } = capture(t, () => codexImage());
    // Hold the first save in its write until the test lets it go.
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    const write = NodeExecutionEnv.prototype.writeFile;
    let writes = 0;
    t.mock.method(NodeExecutionEnv.prototype, "writeFile", async function (this: NodeExecutionEnv, ...args: Parameters<typeof write>) {
        if (++writes === 1) await held;
        return write.apply(this, args);
    });
    const first = call("openai_generate_image", { prompt: "Fox" });
    while (writes === 0) await new Promise((resolve) => setImmediate(resolve));

    const stop = new AbortController();
    const second = call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT));
    // Let the second call get its image and queue its save behind the first.
    while (requests.length < 2) await new Promise((resolve) => setImmediate(resolve));
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
    stop.abort();
    await assert.rejects(second, { message: "The image request was stopped." });

    // Only the first call checks its final name. The stopped call does no file work.
    const probes = t.mock.method(NodeExecutionEnv.prototype, "exists");
    release();
    assert.match((await first).text, /^Saved the image to images\/20261209-183005-fox\.png /);
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(probes.mock.callCount(), 1);
    assert.equal(writes, 1);
    assert.deepEqual(await readdir(join(cwd, "images")), ["20261209-183005-fox.png"]);
});

test("a Stop after the rename publishes the file still reports it", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    const stop = new AbortController();
    const rename = NodeExecutionEnv.prototype.renameFile;
    t.mock.method(NodeExecutionEnv.prototype, "renameFile", async function (this: NodeExecutionEnv, ...args: Parameters<typeof rename>) {
        const result = await rename.apply(this, args);
        stop.abort();
        return result;
    });
    assert.match((await call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT))).text,
        /^Saved the image to images\/20261209-183005-fox\.png /);
    assert.deepEqual(await readdir(join(cwd, "images")), ["20261209-183005-fox.png"]);
});

test("a partial write stopped between chunks leaves no image or temporary file", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    const stop = new AbortController();
    const write = NodeExecutionEnv.prototype.writeFile;
    t.mock.method(NodeExecutionEnv.prototype, "writeFile", async function (this: NodeExecutionEnv, ...[path, _bytes, context]: Parameters<typeof write>) {
        assert.equal((await write.call(this, path, RESULT.subarray(0, 8), context)).ok, true);
        assert.match(path, /^images\/\.openai-image-.*\.tmp$/);
        stop.abort();
        return { ok: false, error: { code: "aborted", message: "interrupted write" } };
    });
    const rename = t.mock.method(NodeExecutionEnv.prototype, "renameFile");
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT)), {
        message: "The image request was stopped.",
    });
    assert.equal(rename.mock.callCount(), 0);
    assert.deepEqual(await readdir(join(cwd, "images")), []);
});

test("a file created during the staged write is kept and the image gets the next name", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    const existing = "images/20261209-183005-fox.png";
    const write = NodeExecutionEnv.prototype.writeFile;
    t.mock.method(NodeExecutionEnv.prototype, "writeFile", async function (this: NodeExecutionEnv, ...args: Parameters<typeof write>) {
        const result = await write.apply(this, args);
        await writeFile(join(cwd, existing), "another writer's file");
        return result;
    });
    assert.match((await call("openai_generate_image", { prompt: "Fox" })).text, /^Saved the image to images\/20261209-183005-fox-2\.png /);
    assert.equal(await readFile(join(cwd, existing), "utf8"), "another writer's file");
    assert.deepEqual(await readFile(join(cwd, "images/20261209-183005-fox-2.png")), RESULT);
});

test("the final name scan can use an earlier name freed during upload", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    const now = new Date(NOW);
    const candidate = (attempt: number) => join(cwd, imageFileName("Fox", now, "png", attempt));
    await mkdir(join(cwd, "images"));
    for (let attempt = 1; attempt < 100; attempt++) await writeFile(candidate(attempt), "occupied");
    const write = NodeExecutionEnv.prototype.writeFile;
    t.mock.method(NodeExecutionEnv.prototype, "writeFile", async function (this: NodeExecutionEnv, ...args: Parameters<typeof write>) {
        const result = await write.apply(this, args);
        await writeFile(candidate(100), "taken during upload");
        await rm(candidate(1));
        return result;
    });
    assert.match((await call("openai_generate_image", { prompt: "Fox" })).text, /^Saved the image to images\/20261209-183005-fox\.png /);
    assert.deepEqual(await readFile(candidate(1)), RESULT);
    assert.equal(await readFile(candidate(100), "utf8"), "taken during upload");
});

test("a failed rename removes the staged image", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    t.mock.method(NodeExecutionEnv.prototype, "renameFile", async () => ({ ok: false, error: { code: "unknown", message: "rename failed" } }));
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }), {
        message: "Could not save the image in the session's folder.",
    });
    assert.deepEqual(await readdir(join(cwd, "images")), []);
});

test("a Stop while the save checks a name ends the call and writes nothing", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    const exists = NodeExecutionEnv.prototype.exists;
    let probing = false;
    t.mock.method(NodeExecutionEnv.prototype, "exists", async function (this: NodeExecutionEnv, ...args: Parameters<typeof exists>) {
        probing = true;
        await held;
        return exists.apply(this, args);
    });
    const writes = t.mock.method(NodeExecutionEnv.prototype, "writeFile");
    const stop = new AbortController();
    const running = call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT));
    while (!probing) await new Promise((resolve) => setImmediate(resolve));
    stop.abort();
    await assert.rejects(running, { message: "The image request was stopped." });
    release();
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(writes.mock.callCount(), 0);
    await assert.rejects(readdir(join(cwd, "images")), { code: "ENOENT" });
});

test("a write that fails for another reason after a Stop reports the save error", async (t) => {
    const { call } = await fixture(t);
    capture(t, () => codexImage());
    const stop = new AbortController();
    t.mock.method(NodeExecutionEnv.prototype, "writeFile", async () => {
        stop.abort();
        return { ok: false, error: { code: "unknown", message: "disk full" } };
    });
    await assert.rejects(call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT)), {
        message: "Could not save the image in the session's folder.",
    });
});

test("a stopped name check lets the next save go at once", async (t) => {
    const { call, cwd } = await fixture(t);
    capture(t, () => codexImage());
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    const exists = NodeExecutionEnv.prototype.exists;
    let probes = 0;
    t.mock.method(NodeExecutionEnv.prototype, "exists", async function (this: NodeExecutionEnv, ...args: Parameters<typeof exists>) {
        if (++probes === 1) await held;
        return exists.apply(this, args);
    });
    const stop = new AbortController();
    const first = call("openai_generate_image", { prompt: "Fox" }, withAbortSignal(stop.signal, BACKGROUND_CONTEXT));
    while (probes === 0) await new Promise((resolve) => setImmediate(resolve));
    stop.abort();
    await assert.rejects(first, { message: "The image request was stopped." });
    // The first check still hangs, but the second call saves.
    const second = await call("openai_generate_image", { prompt: "Fox" });
    assert.match(second.text, /^Saved the image to images\/20261209-183005-fox\.png /);
    release();
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(await readdir(join(cwd, "images")), ["20261209-183005-fox.png"]);
});

test("names files by time and prompt", () => {
    const now = new Date(NOW);
    assert.equal(imageFileName("A  Fox: in the SNOW!!", now, "png", 1), "images/20261209-183005-a-fox-in-the-snow.png");
    assert.equal(imageFileName("Café crème", now, "jpeg", 3), "images/20261209-183005-cafe-creme-3.jpg");
    assert.equal(imageFileName("一只狐狸", now, "webp", 1), "images/20261209-183005-image.webp");
    assert.equal(imageFileName("x".repeat(80), now, "png", 1), `images/20261209-183005-${"x".repeat(40)}.png`);
});
