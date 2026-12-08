import assert from "node:assert/strict";
import { copyFile, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import type { Host, Web } from "./_pocket.d.ts";
import createCodexLbWebSearch from "./codex-lb-web-search.ts";

const TOOL_NAMES = ["codex_lb_web_search", "codex_lb_web_fetch"];
const REMOVE_LEGACY = "The older Codex LB Web Search copy (web-search.ts) is installed. Remove that file, then turn Codex LB Web Search off and on again.";

async function fixture(t: TestContext) {
    const dataDir = await mkdtemp(join(tmpdir(), "codex-lb-web-search-"));
    t.after(() => rm(dataDir, { recursive: true, force: true }));
    const extensions = join(dataDir, "extensions");
    await mkdir(extensions);
    const host: Pick<Host, "dataDir"> = { dataDir };
    const settings: Parameters<Web["settings"]>[0][] = [];
    const web: Pick<Web, "settings"> = { settings: (fields) => { settings.push(fields); } };
    return {
        legacyPath: join(extensions, "web-search.ts"),
        load: () => createCodexLbWebSearch(host as Host, web as Web),
        settings,
    };
}

test("registers the prefixed tools when the older drop-in is absent", async (t) => {
    const { load, settings } = await fixture(t);
    const extension = await load();
    assert.equal(extension.name, "codex-lb-web-search");
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
    assert.deepEqual(settings.flat().map((field) => field.name), ["searchUrl", "apiKey"]);
});

test("fails to load with removal instructions when the older drop-in is installed, even if it is off", async (t) => {
    const { legacyPath, load, settings } = await fixture(t);
    await copyFile(new URL("./web-search.ts", import.meta.url), legacyPath);
    await assert.rejects(load(), { message: REMOVE_LEGACY });
    assert.deepEqual(settings, []);

    await rm(legacyPath);
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("also detects the original search-server-only version", async (t) => {
    const { legacyPath, load } = await fixture(t);
    await writeFile(legacyPath, "/** Search a configured web search API and read public web pages from the Pi Pocket server. */\n");
    await assert.rejects(load(), { message: REMOVE_LEGACY });
});

test("does not block a different extension named web-search.ts", async (t) => {
    const { legacyPath, load } = await fixture(t);
    await writeFile(legacyPath, "/** An unrelated web search extension. */\n");
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});

test("does not block loading when the candidate file cannot be read", {
    skip: process.platform === "win32" || process.getuid?.() === 0,
}, async (t) => {
    const { legacyPath, load } = await fixture(t);
    await writeFile(legacyPath, "/** An unrelated web search extension. */\n", { mode: 0 });
    const extension = await load();
    assert.deepEqual(extension.tools?.map((tool) => tool.name), TOOL_NAMES);
});
