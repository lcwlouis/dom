import type { Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { expect, test } from "./fetching";
import { PREVIEW_PORT } from "./preview";

const id = "a".repeat(32);
const other = "b".repeat(32);
const index = "/app/work/artifacts";
const link = index + "?id=" + id + "&version=1";
const original = "# Weekend\n\nSaturday · park\nSunday · beach\n\n![rain](https://example.org/rain) [link](https://example.org/visit)\n\n<img src='/never-load'>\n";
const itinerary = "# Weekend\n\n## Saturday · Gardens by the Bay\n\n- **09:30** Meet at Bayfront station.\n- **10:00** Walk the Supertree Grove.\n- **12:30** Lunch by the water.\n\n## Sunday · East Coast Park\n\nRent bikes before the lunch crowd, then head to the lagoon for satay.\n\n> Pack sunscreen and a spare shirt.";
const revision = original.replace("beach", "museum");

async function fixture(page: Page) {
  const problems: string[] = [];
  page.on("request", req => {
    const url = new URL(req.url());
    // WebKit reports chat's local image blobs here too. Still reject foreign origins and the trap image.
    const localImage = url.protocol === "blob:" && req.resourceType() === "image";
    if (url.origin !== "http://127.0.0.1:" + PREVIEW_PORT || (url.protocol !== "http:" && !localImage)
        || url.pathname === "/never-load") problems.push(url.href);
  });
  page.on("pageerror", error => problems.push(error.message));
  page.on("console", message => { if (/content security policy/i.test(message.text())) problems.push(message.text()); });
  const bodies = [original, revision];
  const writes: Record<string, unknown>[] = [];
  let deleted = false;
  const meta = { id, version: 2, title: "Weekend itinerary", kind: "markdown", language: null, thread_id: null, message_id: 42, author: "dom", created_at: "2026-11-22T20:30:00Z" };
  const code = { ...meta, id: other, version: 1, current_version: 1, kind: "code", language: "html", thread_id: -1 };
  const history = () => bodies.map((_, i) => ({ version: i + 1, author: i < 2 ? "dom" : "owner", created_at: meta.created_at }));
  const read = (version = bodies.length) => ({ ...meta, ...history()[version - 1], version, current_version: bodies.length, body: bodies[version - 1], history: history() });
  await page.route("**/api/artifacts/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const [, , , key, action] = url.pathname.split("/");
    if (key === "list") return route.fulfill({ json: { items: deleted ? [code] : [read(), code] } });
    if (key === other) return route.fulfill({ json: { ...code, history: history().slice(0, 1), body: "<script>alert(1)</script><img src='/never-load'>" } });
    const version = Number(url.searchParams.get("version") ?? bodies.length);
    if (key !== id || deleted || !bodies[version - 1]) return route.fulfill({ status: 404, json: {} });
    if (!action) {
      const doc = read(version);
      return route.fulfill({ json: url.searchParams.get("metadata") === "true" ? { ...doc, body: undefined } : doc });
    }
    const data = request.postDataJSON();
    writes.push({ action, ...data });
    if (data.base_version !== bodies.length) return route.fulfill({ status: 409, json: {} });
    if (action === "delete") {
      deleted = true;
      return route.fulfill({ json: { ok: true } });
    }
    bodies.push(action === "restore" ? bodies[data.version - 1] : data.body);
    return route.fulfill({ json: read() });
  });
  return { bodies, problems, writes };
}

test("a download serves the exact version open in the reader", async ({ page }) => {
  // An intercepted route doesn't produce a WebKit download. Exercise the attachment headers and bytes from Dom.
  const list = await page.request.get("/api/artifacts/list");
  expect(list.ok()).toBeTruthy();
  const doc = (await list.json()).items.find((item: { title: string }) => item.title === "Station picnic");
  expect(doc.current_version).toBe(2);
  for (const [version, body] of [[1, "Café at noon."], [2, "Museum at two."]] as const) {
    await page.goto(index + "?id=" + doc.id + "&version=" + version);
    const download = page.waitForEvent("download");
    await page.getByRole("link", { name: "Download v" + version }).click();
    expect(await readFile(await (await download).path(), "utf8")).toBe("# Picnic\n\n" + body + "\n");
  }
});

test("a pinned version previews safely, compares, restores and deletes", async ({ page }) => {
  const { bodies, problems, writes } = await fixture(page);
  await page.setViewportSize({ width: 375, height: 700 });
  await page.goto(link + "&download=1");
  await expect(page.getByRole("heading", { name: "Weekend", exact: true })).toBeVisible();
  await expect(page.locator("[data-artifact-reader] img")).toHaveCount(0);
  await expect(page.locator("[data-artifact-reader] .markdown a")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Download v1" })).toHaveAttribute("href", "/api/artifacts/" + id + "/download?version=1");
  await page.getByRole("button", { name: "Source", exact: true }).click();
  await expect(page.locator("[data-artifact-reader] pre")).toContainText("# Weekend");
  await page.getByRole("button", { name: "Latest v2" }).click();
  await page.getByRole("button", { name: "Compare" }).click();
  await expect(page.getByText("Removed: Sunday · beach")).toBeVisible();
  await expect(page.getByText("Added: Sunday · museum")).toBeVisible();
  await page.getByRole("button", { name: "History" }).click();
  await page.getByRole("button", { name: /^v1 / }).click();
  await page.getByRole("button", { name: "Restore v1" }).click();
  await page.getByRole("button", { name: "Create v3" }).click();
  await expect(page.getByText("Sunday · beach", { exact: false })).toBeVisible();
  expect(bodies).toEqual([original, revision, original]);
  expect(writes[0]).toMatchObject({ action: "restore", base_version: 2, version: 1, operation_id: expect.any(String) });
  await page.getByRole("button", { name: "Delete artifact" }).click();
  await page.getByRole("button", { name: "Delete all versions" }).click();
  await expect(page.getByRole("link", { name: /Weekend itinerary/ })).toHaveCount(1);
  expect(writes[1]).toEqual({ action: "delete", base_version: 3 });
  await page.goto(link);
  await expect(page.getByText("Artifact unavailable")).toBeVisible();
  await expect(page.locator("[data-artifact-reader]")).not.toContainText("Weekend");
  expect(problems).toEqual([]);
});

test("two similar titles, inert code and competing revisions", async ({ page }) => {
  const { bodies, problems, writes } = await fixture(page);
  await page.goto(index);
  const rows = page.getByRole("link", { name: /Weekend itinerary/ });
  await expect(rows).toHaveCount(2);
  if (process.env.DOM_SHOTS_DIR) await page.screenshot({ path: process.env.DOM_SHOTS_DIR + "/artifact-index.png" });
  await rows.filter({ hasText: "html" }).click();
  await expect(page.locator("[data-artifact-reader] pre")).toContainText("<script>alert(1)</script>");
  await expect(page.getByRole("link", { name: "Conversation" })).toHaveAttribute("href", /thread=-1.*message=42/);
  await page.goto(index);
  await rows.first().click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const field = page.getByRole("textbox", { name: "Artifact source" });
  await field.fill("Sunday · gallery");
  bodies.push("Sunday · cinema");
  await page.getByRole("button", { name: "Save version" }).click();
  await expect(field).toHaveValue("Sunday · gallery");
  await expect(page.getByText("Sunday · cinema")).toBeVisible();
  await page.getByRole("button", { name: "Save mine as v4" }).click();
  await expect(page.getByText("Sunday · gallery")).toBeVisible();
  expect(bodies.slice(2)).toEqual(["Sunday · cinema", "Sunday · gallery"]);
  expect(writes.map(w => w.base_version)).toEqual([2, 3]);
  expect(writes[0].operation_id).not.toBe(writes[1].operation_id);
  expect(problems).toEqual([]);
});

for (const width of [390, 1280]) {
  test("chat keeps the draft and version at " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    const { bodies, problems } = await fixture(page);
    bodies[0] = itinerary;
    await page.route("**/api/talk?*", async route => {
      if (new URL(route.request().url()).searchParams.has("after")) return route.continue();
      const data = await (await route.fetch()).json();
      data.messages.push({
        id: 424242, msg_id: 424242, mine: false, who: "Dom", text: "Ready.", at: "2026-11-23T00:00:00Z",
        origin: null, edited: false, media: null, artifact: { id, version: 1, title: "Weekend itinerary" },
      });
      await route.fulfill({ json: data });
    });
    await page.goto("/app");
    const draft = page.locator("#talk-draft");
    await draft.fill("Rainy Sunday?");
    await page.getByRole("button", { name: "Open Weekend itinerary v1" }).click();
    await expect(page.getByRole("heading", { name: "Weekend", exact: true })).toBeVisible();
    await expect(draft).toBeVisible({ visible: width > 1000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({ path: process.env.DOM_SHOTS_DIR + "/artifact-chat-" + width + ".png" });
    await page.getByRole("button", { name: "Back to chat" }).click();
    await expect(draft).toHaveValue("Rainy Sunday?");
    await expect(page.getByRole("button", { name: "Open Weekend itinerary v1" })).toBeInViewport();
    await page.goto(link + "&download=1");
    await expect(page.getByRole("link", { name: "Download v1" })).toBeVisible();
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({ path: process.env.DOM_SHOTS_DIR + "/artifact-library-" + width + ".png" });
    expect(problems).toEqual([]);
  });
}

test("a lost save retries its operation and a revoked read removes the source", async ({ page }) => {
  const { problems } = await fixture(page);
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/artifacts/*/edit", async route => {
    sent.push(route.request().postDataJSON());
    if (sent.length === 1) await route.abort();
    else await route.fallback();
  });
  await page.goto(index + "?id=" + id);
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const editor = page.getByRole("textbox", { name: "Artifact source" });
  await editor.fill("Museum café");
  const save = page.getByRole("button", { name: "Save version" });
  await save.click();
  await expect(page.getByText(/No confirmation received/)).toBeVisible();
  await expect(editor).toHaveValue("Museum café");
  await save.click();
  await expect(page.locator("[data-artifact-reader] .markdown")).toContainText("Museum café");
  expect(sent).toHaveLength(2);
  expect(sent[0]).toEqual(sent[1]);
  await page.route("**/api/artifacts/**", route => route.fulfill({ status: 403, json: {} }));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByText("Artifact unavailable")).toBeVisible();
  await expect(page.getByText("Museum café")).toHaveCount(0);
  expect(problems).toEqual([]);
});

test("a source jump selects an exact version in its own side thread", async ({ page }) => {
  const { problems } = await fixture(page);
  const reads: string[] = [];
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/talk?*", async route => {
    const url = new URL(route.request().url());
    if (!url.searchParams.has("thread") || url.searchParams.has("after")) return route.continue();
    reads.push(url.search);
    url.searchParams.delete("message");
    const data = await (await route.fetch({ url: url.href })).json();
    data.messages.push({
      id: 42, msg_id: 42, mine: false, who: "Dom", text: "Done.", at: "2026-11-23T00:00:00Z",
      origin: "artifact", edited: false, media: null, artifact: { id: other, version: 1, title: "Weekend itinerary" },
    });
    if (sent.length) data.messages.push({
      id: 43, msg_id: 43, mine: true, who: "You", text: "Use headings", at: "2026-11-23T00:01:00Z",
      origin: "web", edited: false, media: null,
    });
    await route.fulfill({ json: data });
  });
  await page.route("**/api/talk/send", route => {
    sent.push(route.request().postDataJSON());
    return route.fulfill({ json: {} });
  });
  await page.goto(index + "?id=" + other + "&version=1");
  await page.getByRole("link", { name: "Conversation" }).click();
  await expect(page.getByRole("log", { name: /^Side thread/ }).locator('[data-message="42"]')).toBeInViewport();
  expect(reads[0]).toMatch(/thread=-1&message=42/);
  await page.locator("#side-draft").fill("Use headings");
  await page.getByRole("button", { name: "Open Weekend itinerary v1" }).click();
  await page.getByRole("button", { name: "Ask Dom to revise" }).click();
  await expect(page.getByText("Revising Weekend itinerary · v1")).toBeVisible();
  await page.locator("#side-draft").press("Enter");
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({ text: "Use headings", artifact_id: other, artifact_version: 1, thread: -1 });
  await expect(page.getByRole("log", { name: /^Side thread/ }).locator('[data-message="43"]')).toBeInViewport();
  await expect(page.getByText("Revising Weekend itinerary · v1")).toHaveCount(0);
  expect(problems).toEqual([]);
});

test("a refused write keeps a readable edit but a revoked read clears it", async ({page}) => {
  await fixture(page);
  await page.route("**/api/artifacts/*/edit", route => route.fulfill({status: 403, json: {}}));
  await page.goto(index + "?id=" + id);
  await page.getByRole("button", {name: "Edit", exact: true}).click();
  const editor = page.getByRole("textbox", {name: "Artifact source"});
  await editor.fill("An unsaved change");
  await page.getByRole("button", {name: "Save version"}).click();
  await expect(page.getByText(/Save was refused/)).toBeVisible();
  await expect(editor).toHaveValue("An unsaved change");
  await expect(page.getByRole("button", {name: "Copy draft"})).toBeEnabled();
  await page.route("**/api/artifacts/**", route => route.fulfill({status: 404, json: {}}));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByText("Artifact unavailable")).toBeVisible();
  await expect(editor).toHaveCount(0);
});

test("a recovered refresh clears the warning without reloading a pinned comparison", async ({page}) => {
  await fixture(page);
  let older = 0, fail = false;
  await page.route("**/api/artifacts/**", route => {
    if (new URL(route.request().url()).searchParams.get("version") === "1") older++;
    return fail ? route.fulfill({status: 503, json: {}}) : route.fallback();
  });
  await page.goto(index + "?id=" + id);
  await page.getByRole("button", {name: "Compare"}).click();
  await expect(page.getByText("Added: Sunday · museum")).toBeVisible();
  expect(older).toBe(1);
  const refresh = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  fail = true;
  await refresh();
  await expect(page.getByText(/Couldn’t check this version/)).toBeVisible();
  fail = false;
  await refresh();
  await expect(page.getByText(/Couldn’t check this version/)).toHaveCount(0);
  await expect(page.getByText("Added: Sunday · museum")).toBeVisible();
  expect(older).toBe(1);
});

test("long drafts bring confirmations into view and return focus on cancel", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 700 });
  const { bodies, writes } = await fixture(page);
  bodies[0] = bodies[1] = itinerary.repeat(30);
  for (const [version, action, confirm] of [[1, "Restore v1", "Create v3"], [2, "Delete artifact", "Delete all versions"]] as const) {
    await page.goto(index + "?id=" + id + "&version=" + version);
    const trigger = page.getByRole("button", { name: action });
    await trigger.click();
    await expect(page.getByRole("button", { name: confirm })).toBeInViewport({ ratio: 1 });
    await expect(page.locator("[data-artifact-reader] header p:focus")).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(trigger).toBeFocused();
    await expect(trigger).toBeInViewport();
  }
  expect(writes).toEqual([]);
});

test("a pinned artifact refreshes just its version history and still notices deletion", async ({ page }) => {
  const { bodies } = await fixture(page);
  const reads: URL[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/artifacts/" + id)) reads.push(url);
  });
  await page.goto(link);
  await expect(page.getByRole("button", { name: "Latest v2" })).toBeVisible();
  bodies.push("A new revision");
  const refresh = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await refresh();
  await expect(page.getByRole("button", { name: "Latest v3" })).toBeVisible();
  expect(reads.map(u => u.searchParams.get("metadata"))).toEqual([null, "true"]);
  expect(reads.map(u => u.searchParams.get("version"))).toEqual(["1", "1"]);
  await expect(page.getByText("Sunday · beach", { exact: false })).toBeVisible();
  await page.route("**/api/artifacts/**", route => route.fulfill({ status: 404, json: {} }));
  await refresh();
  await expect(page.getByText("Artifact unavailable")).toBeVisible();
  await expect(page.locator("[data-artifact-reader]")).not.toContainText("Weekend");
});

test("an unsuccessful background check never erases an actionable save error", async ({page}) => {
  await fixture(page);
  await page.route("**/api/artifacts/*/edit", route => route.fulfill({status: 403, json: {}}));
  await page.goto(index + "?id=" + id);
  await page.getByRole("button", {name: "Edit", exact: true}).click();
  const editor = page.getByRole("textbox", {name: "Artifact source"});
  await editor.fill("Keep this draft");
  await page.getByRole("button", {name: "Save version"}).click();
  await expect(page.getByText(/Save was refused/)).toBeVisible();
  await page.route("**/api/artifacts/**", route => route.fulfill({status: 503, json: {}}));
  const response = page.waitForResponse(r => r.status() === 503 && r.url().includes("/artifacts/"));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await (await response).finished();
  await expect(page.getByText(/Couldn’t check this version/)).toBeVisible();
  await expect(page.getByText(/Save was refused/)).toBeVisible();
  await expect(editor).toHaveValue("Keep this draft");
});

test("All artifacts returns to the existing list entry, even after changing versions", async ({ page }) => {
  await fixture(page);
  await page.goto(index);
  await expect(page.locator(`a[href*="id=${id}"]`)).toBeVisible();
  const position = await page.evaluate(() => history.state.routeIndex);
  await page.locator(`a[href*="id=${id}"]`).click();
  await page.getByRole("button", { name: "History" }).click();
  await page.getByRole("button", { name: /^v1 / }).click();
  await page.getByRole("button", { name: "All artifacts" }).click();
  await expect(page.locator(`a[href*="id=${id}"]`)).toBeVisible();
  expect(await page.evaluate(() => history.state.routeIndex)).toBe(position);
  await page.goForward();
  await expect(page.getByRole("button", { name: "Latest v2" })).toBeVisible();
});

test("a hidden reader drops a slow check, then rechecks the pinned permission once on return", async ({page}) => {
  await fixture(page);
  await page.goto(link);
  await expect(page.getByRole("button", { name: "Latest v2" })).toBeVisible();
  let checks = 0;
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/artifacts/**", async route => {
    checks++;
    if (checks === 1) {
      await held;
      return route.fallback();
    }
    return route.fulfill({status: 404, json: {}});
  });
  const visible = (show: boolean) => page.evaluate(show => {
    Object.defineProperty(document, "hidden", { value: !show, configurable: true });
    document.dispatchEvent(new Event("visibilitychange"));
  }, show);
  try {
    await visible(true);
    await expect.poll(() => checks).toBe(1);
    await visible(true);
    await visible(false);
    expect(checks).toBe(1);
    await visible(true);
    await expect(page.getByText("Artifact unavailable")).toBeVisible({ timeout: 2000 });
    expect(checks).toBe(2);
  } finally {
    release();
  }
});

test("a direct draft link replaces only itself on All artifacts", async ({page}) => {
  await fixture(page);
  await page.goto("/app/today");
  await page.goto(link);
  await page.getByRole("button", { name: "All artifacts" }).click();
  await expect(page).toHaveURL(new RegExp(index + "$"));
  await page.goBack();
  await expect(page).toHaveURL(/\/app\/today$/);
});
