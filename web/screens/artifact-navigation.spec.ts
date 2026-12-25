import type { Page } from "@playwright/test";

import { expect, test } from "./fetching";

// History around the artifact reader: unsaved edits survive Back and search, closing leaves no duplicate entry,
// and a direct link still closes to the conversation.

const id = "a".repeat(32);
const meta = {
  id, title: "Weekend itinerary", kind: "markdown", language: null, thread_id: null, message_id: 42,
  author: "dom", created_at: "2026-11-22T20:30:00Z",
};

async function fixture(page: Page, look: "new" | "classic" = "new") {
  await page.addInitScript((value) => localStorage.setItem("dom-look", value), look);
  const history = [1, 2].map((version) => ({ version, author: "dom", created_at: meta.created_at }));
  await page.route("**/api/artifacts/**", (route) => {
    const version = Number(new URL(route.request().url()).searchParams.get("version") ?? 2);
    return route.fulfill({ json: { ...meta, version, current_version: 2, body: `Plan ${version}`, history } });
  });
  await page.route("**/api/talk?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.has("thread") || url.searchParams.has("after")) return route.continue();
    const data = await (await route.fetch()).json();
    data.messages.push({
      id: 424242, msg_id: 424242, mine: false, who: "Dom", text: "Ready.", at: "2026-11-23T00:00:00Z",
      origin: null, edited: false, media: null, artifact: { id, version: 1, title: meta.title },
    });
    await route.fulfill({ json: data });
  });
}

/** Answer each confirmation in turn, and record what was asked. */
function confirmations(page: Page, ...answers: boolean[]) {
  const asked: string[] = [];
  page.on("dialog", (dialog) => {
    asked.push(dialog.message());
    void (answers[asked.length - 1] ? dialog.accept() : dialog.dismiss());
  });
  return asked;
}

const back = (page: Page) => page.evaluate(() => history.back());
const open = (page: Page) => page.getByRole("button", { name: "Open Weekend itinerary v1" });
const reader = (page: Page) => page.getByRole("region", { name: "Artifact reader" });
const source = (page: Page) => page.getByRole("textbox", { name: "Artifact source" });
const close = (page: Page) => page.getByRole("button", { name: "Back to chat" });

async function edit(page: Page) {
  // The direct link and the card may start on an older version; only the latest can be edited.
  const latest = page.getByRole("button", { name: "Latest v2" });
  await expect(latest.or(page.getByRole("button", { name: "Edit", exact: true }))).toBeVisible();
  if (await latest.isVisible()) await latest.click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  await source(page).fill("Unsaved plan");
}

/** /app/chats, then the DM through a link: the conversation is not the first entry. */
async function conversation(page: Page) {
  await page.goto("/app/chats");
  await page.locator('a[href="/app"]:visible').first().click();
  await expect(open(page)).toBeVisible();
}

for (const look of ["new", "classic"] as const) {
  test(`Back over a side thread's entry keeps an unsaved draft (${look})`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await fixture(page, look);
    const asked = confirmations(page, false, true);
    await conversation(page);
    await page.getByRole("button", { name: /^Side thread · 2 messages/ }).click();
    await expect(page).toHaveURL(/thread=-1/);
    await open(page).click();
    await edit(page);

    await back(page);
    await expect.poll(() => asked.length).toBe(1);
    await expect(page).toHaveURL(/artifact=/);
    await expect(source(page)).toHaveValue("Unsaved plan");

    await back(page);
    await expect(reader(page)).toHaveCount(0);
    await expect(page).toHaveURL(/\/app\?thread=-1$/);
    expect(asked).toHaveLength(2);
  });
}

test("closing the reader leaves one conversation entry and asks once", async ({ page }) => {
  await fixture(page);
  const asked = confirmations(page, false, true);
  await conversation(page);
  await open(page).click();
  await edit(page);
  await close(page).click();
  await expect(source(page)).toHaveValue("Unsaved plan");
  await close(page).click();
  await expect(reader(page)).toHaveCount(0);
  await expect(page).toHaveURL(/\/app$/);
  await expect(open(page)).toBeFocused();
  expect(asked).toEqual(["Discard unsaved changes?", "Discard unsaved changes?"]);
  await back(page);
  await expect(page).toHaveURL(/\/app\/chats$/);
});

test("Ask Dom to revise goes back and keeps the selection on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await fixture(page);
  await conversation(page);
  await open(page).click();
  await page.getByRole("button", { name: "Latest v2" }).click();
  await page.getByRole("button", { name: "Ask Dom to revise" }).click();
  await expect(page.getByText("Revising Weekend itinerary · v2")).toBeVisible();
  await expect(page.locator("#talk-draft")).toBeFocused();
  await back(page);
  await expect(page).toHaveURL(/\/app\/chats$/);
});

test("a direct link closes to the conversation without going back", async ({ page }) => {
  await fixture(page);
  const asked = confirmations(page, true);
  await page.goto(`/app?artifact=${id}&version=2`);
  const length = await page.evaluate(() => history.length);
  await edit(page);
  await close(page).click();
  await expect(reader(page)).toHaveCount(0);
  await expect(page).toHaveURL(/\/app$/);
  await expect(open(page)).toBeVisible();
  expect(await page.evaluate(() => history.length)).toBe(length);
  expect(asked).toHaveLength(1);
});

test("search asks before discarding an unsaved draft", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await fixture(page);
  const asked = confirmations(page, false, true);
  await page.goto(`/app/work/artifacts?id=${id}`);
  await edit(page);
  const search = page.locator("#global-search");
  await search.fill("beach");
  await search.press("Enter");
  await expect.poll(() => asked.length).toBe(1);
  await expect(source(page)).toHaveValue("Unsaved plan");
  await search.press("Enter");
  await expect(page).toHaveURL(/\/app\/search\?q=beach/);
  expect(asked).toHaveLength(2);
});

test("a revision stays pinned to its version through Trace and the submitted request", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await fixture(page);
  await conversation(page);
  await open(page).click();
  await page.getByRole("button", { name: "Latest v2" }).click();
  await page.getByRole("button", { name: "Ask Dom to revise" }).click();
  const draft = page.locator("#talk-draft");
  await draft.fill("Add a train ride");
  const trace = page.getByRole("button", { name: "Trace" });
  await trace.click();
  await expect(trace).toHaveAttribute("aria-pressed", "true");
  // Trace remounts the conversation. Keep the return load pending while checking the restored draft.
  const reload = Promise.withResolvers<void>();
  await page.route("**/api/talk?*", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (!params.has("trace") && !params.has("after")) await reload.promise;
    await route.fallback();
  });
  await trace.click();
  await expect(trace).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByText("Revising Weekend itinerary · v2")).toBeVisible();
  await expect(draft).toHaveValue("Add a train ride");
  await expect(draft).toBeDisabled();
  reload.resolve();
  await expect(draft).toBeEnabled();
  await page.route("**/api/talk/send", route => route.fulfill({ json: { ok: true, msg_id: 555 } }));
  const sent = page.waitForRequest("**/api/talk/send");
  await draft.press("Enter");
  expect((await sent).postDataJSON()).toMatchObject({
    text: "Add a train ride", artifact_id: id, artifact_version: 2,
  });
  await expect(page.getByText("Revising Weekend itinerary · v2")).toHaveCount(0);
});
