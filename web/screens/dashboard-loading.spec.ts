import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
import type { ModelSettings, ProviderSetup } from "../src/lib/api";

// Several tests here leave a read unanswered, which never ends by itself.
test.afterEach(({ page }) => page.unrouteAll({ behavior: "ignoreErrors" }));

function reads(page: Page) {
  const paths: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/") && request.method() === "GET") paths.push(path);
  });
  return paths;
}

test("Chat refreshes the room list on return and leaves Today to the Today page", async ({ page }) => {
  await page.clock.install();
  const paths = reads(page);
  const listed = () => paths.filter(path => path === "/api/chats/list").length;
  await page.goto("/app");
  await expect(page.locator("[data-chat-title]")).toBeVisible();
  await expect.poll(listed).toBe(1);
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.fastForward(15_000);
  expect(listed()).toBe(1);
  await page.evaluate(() => {
    Reflect.deleteProperty(document, "visibilityState");
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect.poll(listed).toBe(2);
  expect(paths).not.toContain("/api/home");
  await page.goto("/app/today");
  await expect(page.locator("#schedule-title")).toBeVisible();
  await expect.poll(() => paths.includes("/api/home/calendar")).toBe(true);
  expect(paths).not.toContain("/api/work/reminders");
});

test("Permissions renders without waiting for model status or probing Services", async ({ page }) => {
  const paths = reads(page);
  await page.route("**/api/models", () => {});
  await page.goto("/app/system?section=permissions");
  await expect(page.locator("#permission-search")).toBeVisible();
  expect(paths).not.toContain("/api/services");
});

test("Google loads even if services and model status stall", async ({ page }) => {
  const paths = reads(page);
  await page.route("**/api/models", () => {});
  await page.route("**/api/services", () => {});
  await page.goto("/app/system?section=services");
  await expect(page.locator("#google-title")).toBeVisible();
  await expect.poll(() => paths.includes("/api/integrations/google")).toBe(true);
  expect(paths).not.toContain("/api/permissions");
});

test("Media defers the optional lists until their sections approach", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 568 });
  const paths = reads(page);
  const files = Array.from({ length: 40 }, (_, i) => ({
    chat_id: 7, msg_id: i + 1, kind: "photo", chat: "Sample room", at: "2026-01-01", text: "Photo " + i, stored: false,
  }));
  await page.route("**/api/media/files", route => route.fulfill({ json: { files, next: null } }));
  await page.goto("/app/work/library");
  await expect(page.getByRole("searchbox", { name: "Filter media" })).toBeVisible();
  expect(paths).not.toContain("/api/work/own");
  expect(paths).not.toContain("/api/work/briefs");
  await page.locator("#library-docs").scrollIntoViewIfNeeded();
  await expect.poll(() => paths.includes("/api/work/own") && paths.includes("/api/work/briefs")).toBe(true);
});

test("a mismatch between the settings reads cannot pair old permissions with a new save revision", async ({ page }) => {
  await page.route("**/api/permissions", async route => {
    const data = await (await route.fetch()).json();
    await route.fulfill({ json: { ...data, revision: "earlier" } });
  }, { times: 1 });
  await page.goto("/app/system");
  await expect(page.getByText(/Settings changed while loading/)).toBeVisible();
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByRole("heading", { name: "Model routes" })).toBeVisible();
});

test("a successful shell response opens Memory even with the next poll in flight", async ({ page }) => {
  await page.clock.install();
  const pending: Array<() => Promise<void>> = [];
  await page.route("**/api/shell", route => {
    pending.push(() => route.fulfill({ json: { waiting: 0, version: "test", memory_layered: false } }));
  });
  await page.goto("/app/memory");
  await expect.poll(() => pending.length).toBe(1);
  await page.clock.fastForward(11_000);
  await expect.poll(() => pending.length).toBe(2);
  await pending[0]();
  await expect(page.locator('a[href="/app/memory?file=SOUL.md"]').first()).toBeVisible();
});

for (const action of ["Edit", "Remove"]) {
  test(`a delayed settings refresh invalidates an open provider ${action} on revision change`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 950 });
    // The provider lifecycle test removes Spare box on the shared preview server. Give this page its own
    // unused provider on both reads so only the revision changes, regardless of test order or sharding.
    const provider: ProviderSetup = {
      name: "Revision fixture", kind: "openai", type: "chat", base_url: "http://revision.fixture:8000/v1",
      api_key_env: null, key_set: false, is_local: true, saved: true, listable: true, uses: [],
      capabilities: { effort: "per_model", efforts: [], default_effort: null, listing: true },
    };
    let hold = false;
    const pending: Array<() => Promise<void>> = [];
    await page.route("**/api/models", async route => {
      const response = await route.fetch();
      const data: ModelSettings = await response.json();
      data.providers.push(provider);
      if (hold) pending.push(() => route.fulfill({ response, json: { ...data, revision: "changed" } }));
      else await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system?section=providers");
    const button = page.getByRole("button", { name: action + " " + provider.name, exact: true });
    await expect(button).toBeVisible();
    await page.getByRole("link", { name: "Services", exact: true }).click();
    await expect(page.locator("#google-title")).toBeVisible();
    hold = true;
    await page.getByRole("link", { name: "Providers", exact: true }).click();
    await expect.poll(() => pending.length).toBe(1);
    await button.click();
    const form = action === "Edit" ? page.getByLabel("Base URL") : page.getByRole("alertdialog");
    await expect(form).toBeVisible();
    await pending[0]();
    await expect(form).toBeHidden();
    await expect(button).toBeEnabled();
  });
}

test("a running meaning index polls only progress and refreshes its estimate on completion", async ({ page }) => {
  await page.clock.install();
  let estimates = 0;
  const requests = reads(page);
  let done = 16;
  await page.route("**/api/memory/index/estimate", route => {
    estimates++;
    return route.fulfill({ json: {
      items: 48, rough_seconds: 26, model: "fixture-model", staged: done < 48, rebuild: false, revision: "index-test",
    } });
  });
  await page.route("**/api/memory/index/progress", route => route.fulfill({ json: {
    done, left: 48 - done, model: "fixture-model", state: done === 48 ? "idle" : "running", last_error: "", stale: false,
  } }));
  await page.goto("/app/system");
  await page.locator("summary").filter({ hasText: "Meaning index" }).click();
  const index = page.getByRole("region", { name: "Meaning index" });
  await expect(index.getByText("Running", { exact: true })).toBeVisible();
  const initial = estimates;
  expect(initial).toBeGreaterThan(0);
  done = 32;
  await page.clock.fastForward(3100);
  await expect(index.getByText("32", { exact: true })).toBeVisible();
  expect(estimates).toBe(initial);
  const polls = () => requests.filter(path => path === "/api/memory/index/progress").length;
  const prior = polls();
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  done = 48;
  await page.clock.fastForward(30_000);
  expect(polls()).toBe(prior);
  await page.evaluate(() => {
    Reflect.deleteProperty(document, "visibilityState");
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(index.getByText("Idle", { exact: true })).toBeVisible();
  await expect(index.getByRole("button", { name: "Confirm reindex" })).toHaveCount(0);
  expect(estimates).toBe(initial + 1);
});

test("Today starts calendar and goals when the shell confirms an owner, even on a slow first load", async ({ page }) => {
  const paths = reads(page);
  let release!: () => void;
  const held = new Promise<void>(done => { release = done; });
  await page.route("**/api/home", async route => {
    await held;
    await route.continue();
  });
  try {
    await page.goto("/app/today");
    await expect.poll(() => paths.includes("/api/shell") && paths.includes("/api/home")).toBe(true);
    await expect.poll(() => paths.includes("/api/home/calendar") && paths.includes("/api/goals")).toBe(true);
    await expect(page.getByRole("heading", { name: "Today", level: 1 })).toBeVisible();
    await expect(page.getByText("Coming up", { exact: true })).not.toBeVisible();
  } finally { release(); }
  await expect(page.getByText("Coming up", { exact: true })).toBeVisible();
  await expect(page.locator("#goals-title")).toBeVisible();
  for (const path of ["/api/home/calendar", "/api/goals"]) expect(paths.filter(p => p === path)).toHaveLength(1);
});

test("Today doesn't contact the owner services when the bot hasn't been claimed", async ({ page }) => {
  const paths = reads(page);
  await page.route("**/api/shell", route => route.fulfill({ json: { status: null, waiting: 0, version: "test" } }));
  await page.route("**/api/home", route => route.fulfill({ json: { setup: true } }));
  await page.goto("/app/today");
  await expect(page.getByRole("heading", { name: "Claim Dom in Telegram" })).toBeVisible();
  expect(paths).not.toContain("/api/home/calendar");
  expect(paths).not.toContain("/api/goals");
});

// Chat asks for the open chat's messages beside the chat list, not after it (Chat.svelte's early read).
const GROUP = -4001; // "Weekend crew" in the preview

/** The reads of a whole page of messages, by the chat they named ("" is the owner's DM). */
function pageReads(page: Page) {
  const chats: string[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname !== "/api/talk" || ["after", "before", "request_id"].some(key => url.searchParams.has(key))) return;
    chats.push(url.searchParams.get("chat") ?? "");
  });
  return chats;
}
const dmLog = (page: Page) => page.getByRole("log", { name: "Conversation with Dom" });
const rooms = (page: Page) => page.getByRole("navigation", { name: "Chats" });

test("Chat asks for the messages while the chat list is still on its way, and only once", async ({ page }) => {
  const chats = pageReads(page);
  let release!: () => void;
  const held = new Promise<void>(done => { release = done; });
  await page.route("**/api/chats/list", async route => {
    await held;
    await route.continue();
  });
  try {
    await page.goto("/app");
    await expect.poll(() => chats).toEqual([""]);
    // Nothing shows until the list says who the owner is.
    await expect(page.locator("[data-message]")).toHaveCount(0);
  } finally { release(); }
  await expect(dmLog(page).locator("[data-message]").first()).toBeVisible();
  expect(chats).toEqual([""]);
});

test("Chat reads again on returning to the chat it opened with", async ({ page }) => {
  const chats = pageReads(page);
  await page.goto("/app");
  await expect(dmLog(page)).toBeVisible();
  await rooms(page).getByRole("link", { name: /Weekend crew/ }).click();
  await expect(page.getByRole("log", { name: "Conversation in Weekend crew" })).toBeVisible();
  await rooms(page).getByRole("link", { name: /^Dom/ }).click();
  await expect(dmLog(page)).toBeVisible();
  await expect.poll(() => chats).toEqual(["", String(GROUP), ""]);
});

test("Chat drops its early read when the chat list fails, and the retry reads fresh", async ({ page }) => {
  const chats = pageReads(page);
  await page.route("**/api/chats/list", route => route.fulfill({ status: 500, json: {} }), { times: 1 });
  await page.goto("/app");
  await expect(page.getByText("Couldn't open the conversation")).toBeVisible();
  await page.getByRole("region", { name: "Your DM with Dom" }).getByRole("button", { name: "Try again" }).click();
  await expect(dmLog(page).locator("[data-message]").first()).toBeVisible();
  expect(chats).toEqual(["", ""]);
});

test("Chat makes its usual read when the early one fails", async ({ page }) => {
  const chats = pageReads(page);
  const errors: Error[] = [];
  page.on("pageerror", error => errors.push(error));
  let release!: () => void;
  const held = new Promise<void>(done => { release = done; });
  await page.route("**/api/chats/list", async route => {
    await held;
    await route.continue();
  });
  await page.route("**/api/talk*", route => route.fulfill({ status: 500, json: {} }), { times: 1 });
  try {
    const failed = page.waitForResponse(response => new URL(response.url()).pathname === "/api/talk");
    await page.goto("/app");
    expect((await failed).status()).toBe(500);
  } finally { release(); }
  await expect(dmLog(page).locator("[data-message]").first()).toBeVisible();
  expect(chats).toEqual(["", ""]);
  expect(errors).toEqual([]);
});
