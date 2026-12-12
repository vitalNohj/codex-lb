import assert from "node:assert/strict";
import { copyFile, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import type { Host, Web } from "./_pocket.d.ts";
import createOpenAiWebSearch, { remoteSessions } from "./openai-web-search.ts";

const TOOL_NAMES = ["openai_web_search", "openai_web_fetch"];
const REMOVE_ORIGINAL = "Remove the older web search file from your extensions folder: web-search.ts. Then turn OpenAI Web Search off and on again.";
const SEARCH_SERVER_ONLY_HEADER = "/** Search a configured web search API and read public web pages from the Pi Pocket server. */\n";

async function fixture(t: TestContext) {
    const dataDir = await mkdtemp(join(tmpdir(), "openai-web-search-"));
    t.after(() => rm(dataDir, { recursive: true, force: true }));
    const extensions = join(dataDir, "extensions");
    await mkdir(extensions);
    const host: Pick<Host, "dataDir"> = { dataDir };
    const settings: Parameters<Web["settings"]>[0][] = [];
    const web: Pick<Web, "settings"> = { settings: (fields) => { settings.push(fields); } };
    return {
        originalPath: join(extensions, "web-search.ts"),
        previousPath: join(extensions, "codex-lb-web-search.ts"),
        load: () => createOpenAiWebSearch(host as Host, web as Web),
        settings,
    };
}

test("opts into Pi Pocket runner sessions", () => {
    assert.equal(remoteSessions, true);
});

test("registers the OpenAI tools when the older drop-ins are absent", async (t) => {
    const { load, settings } = await fixture(t);
    const extension = await load();
    assert.equal(extension.name, "openai-web-search");
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
    assert.deepEqual(settings.flat().map((field) => field.name), ["searchUrl", "apiKey"]);
});

test("fails to load when the original drop-in is installed, even if it is off", async (t) => {
    const { originalPath, load, settings } = await fixture(t);
    await copyFile(new URL("./web-search.ts", import.meta.url), originalPath);
    await assert.rejects(load(), { message: REMOVE_ORIGINAL });
    assert.deepEqual(settings, []);

    await rm(originalPath);
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("also detects the original search-server-only version", async (t) => {
    const { originalPath, load } = await fixture(t);
    await writeFile(originalPath, SEARCH_SERVER_ONLY_HEADER);
    await assert.rejects(load(), { message: REMOVE_ORIGINAL });
});

test("fails to load when the previous gallery drop-in is installed, even if it is off", async (t) => {
    const { previousPath, load, settings } = await fixture(t);
    await writeFile(previousPath, "");
    await assert.rejects(load(), {
        message: "Remove the older web search file from your extensions folder: codex-lb-web-search.ts. Then turn OpenAI Web Search off and on again.",
    });
    assert.deepEqual(settings, []);

    await rm(previousPath);
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("reports both older files in one load error", async (t) => {
    const { originalPath, previousPath, load, settings } = await fixture(t);
    await copyFile(new URL("./web-search.ts", import.meta.url), originalPath);
    await writeFile(previousPath, "");
    await assert.rejects(load(), {
        message: "Remove the older web search files from your extensions folder: web-search.ts, codex-lb-web-search.ts. Then turn OpenAI Web Search off and on again.",
    });
    assert.deepEqual(settings, []);
});

test("does not block a different extension named web-search.ts", async (t) => {
    const { originalPath, load } = await fixture(t);
    await writeFile(originalPath, "/** An unrelated web search extension. */\n");
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("does not block a directory named like the previous gallery drop-in", async (t) => {
    const { previousPath, load } = await fixture(t);
    await mkdir(previousPath);
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("does not block loading when the original drop-in cannot be read", {
    skip: process.platform === "win32" || process.getuid?.() === 0,
}, async (t) => {
    const { originalPath, load } = await fixture(t);
    await writeFile(originalPath, SEARCH_SERVER_ONLY_HEADER, { mode: 0 });
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});
