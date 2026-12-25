import { expect, type Page, type Route } from "@playwright/test";
import type { AccessData, ActivitiesData, CarriedData, CarriedStatus, PermissionHistoryRow } from "../src/lib/api";
import { test } from "./classic";

const NOW = new Date("2026-11-22T20:30:00Z");
const searchParams = (route: Route) => new URL(route.request().url()).searchParams;

async function accessHistory(page: Page) {
  await page.goto("/app/system/access");
  await page.getByRole("tab", { name: "Approvals history" }).click();
  return page.getByRole("list", { name: "Approvals history" });
}

async function accessFixture(page: Page) {
  const data: AccessData = await (await page.request.get("/api/access")).json();
  const row: PermissionHistoryRow = {
    id: 1, action: "visit_site", action_label: "Visit an unfamiliar site", google: false,
    site: "blocked.example", detail: "", status: "rejected", decided_via: "",
    created_at: NOW.toISOString(), decided_at: null,
  };
  const other = { ...row, id: 2, site: "allowed.example", status: "auto_allowed" };
  return { data, row, other };
}

test("B088 shows a failed approvals filter read and retries the selected filter", async ({ page }) => {
  const { data, row, other } = await accessFixture(page);
  let filteredReads = 0;
  await page.route(/\/api\/access(?:\?.*)?$/, (route) => {
    if (!searchParams(route).has("status")) return route.fulfill({ json: { ...data, history: [row, other] } });
    expect(searchParams(route).get("status")).toBe("rejected");
    if (++filteredReads === 1) return route.fulfill({ status: 503 });
    return route.fulfill({ json: { ...data, history: [row] } });
  });

  const history = await accessHistory(page);
  await expect(history.getByText(other.site)).toBeVisible();
  await page.getByLabel("Outcome").selectOption("rejected");
  await expect(page.getByText("Couldn't load approvals history")).toBeVisible();
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(history.getByText(row.site)).toBeVisible();
  await expect(history.getByText(other.site)).toBeHidden();
  await expect(page.getByText("Couldn't load approvals history")).toBeHidden();
  expect(filteredReads).toBe(2);
});

test("B089 refreshes the chosen action and outcome after an Access write", async ({ page }) => {
  const { data, row, other } = await accessFixture(page);
  const updated = { ...row, id: 3, site: "newly-rejected.example" };
  const unrelated: PermissionHistoryRow = { ...row, id: 4, action: "download", site: "download.example" };
  const action = data.actions.find((item) => item.id === "visit_site")!;
  action.policy = "ask";
  let written = false;
  await page.route(/\/api\/access(?:\?.*)?$/, (route) => {
    const params = searchParams(route);
    const rows = [written ? updated : row, other, unrelated];
    return route.fulfill({ json: {
      ...data, history: rows.filter((item) =>
        (!params.has("status") || params.get("status") === item.status)
        && (!params.has("action") || params.get("action") === item.action)),
    } });
  });
  await page.route("**/api/access/policy", (route) => {
    expect(route.request().postDataJSON()).toEqual({ action: "visit_site", policy: "never" });
    written = true;
    action.policy = "never";
    return route.fulfill({ json: { ...data, history: [updated, other, unrelated], message: "Saved." } });
  });

  const history = await accessHistory(page);
  const actionFilter = page.getByRole("group", { name: "Filter approvals history" }).getByLabel("Action", { exact: true });
  await actionFilter.selectOption("visit_site");
  await page.getByLabel("Outcome").selectOption("rejected");
  await expect(history.getByText(row.site)).toBeVisible();
  await expect(history.getByText(other.site)).toBeHidden();
  await page.getByRole("tab", { name: "Permissions" }).click();
  const policy = page.getByRole("group", { name: `Policy for ${action.label}` });
  await policy.getByRole("button", { name: "Never" }).click();
  await expect(policy.getByRole("button", { name: "Never" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("tab", { name: "Approvals history" }).click();

  await expect(actionFilter).toHaveValue("visit_site");
  await expect(page.getByLabel("Outcome")).toHaveValue("rejected");
  await expect(history.getByText(updated.site)).toBeVisible();
  await expect(history.getByText(other.site)).toBeHidden();
  await expect(history.getByText(unrelated.site)).toBeHidden();
});

test("B090 refreshes a hold when the next timer tick comes after its deadline window", async ({ page }) => {
  const data: ActivitiesData = await (await page.request.get("/api/memory/activities")).json();
  const chat = data.chats[0];
  const held = { position: "activity" as const, text: "is at the market", pending: true, event_id: 812,
    visible_at: new Date(NOW.getTime() + 20_000).toISOString() };
  let reads = 0;
  await page.route("**/api/memory/activities", (route) => route.fulfill({ json: {
    ...data, settings: { ...data.settings, mode: "on" },
    chats: [{ ...chat, on: true, hears: [{ ...held, pending: ++reads === 1 }] }],
  } }));

  await page.clock.install({ time: NOW });
  await page.clock.pauseAt(new Date(NOW.getTime() + 1_000));
  await page.goto("/app/memory/activities");
  const undo = page.getByRole("button", { name: /Undo.*is at the market/ });
  await expect(undo).toBeVisible();
  await page.clock.fastForward(60_000);
  await expect(page.getByText("hears is at the market")).toBeVisible();
  await expect(undo).toBeHidden();
  await page.clock.fastForward(60_000);
  expect(reads).toBe(2);
});

const carried = (statuses: CarriedStatus[], next: number | null = null, tz = "UTC"): CarriedData => ({
  statuses, next, tz, mode: "on", chats: [],
});
const status = (id: number, name: string): CarriedStatus => ({
  id, position: "activity", specific: name, general: null, cover: null, state: null, source_msg: null,
  started: NOW.toISOString(), ended_at: NOW.toISOString(), ended: "done", ended_words: "done",
  live: false, heard: [], started_local: "Sun 22 Nov 20:30",
});

test("B091 clearing From sends no lower bound", async ({ page }) => {
  await page.clock.setFixedTime(NOW);
  const recent = status(2, "is on a recent walk");
  const old = status(1, "was on an older walk");
  await page.route("**/api/memory/carried?*", (route) => route.fulfill({
    json: carried(searchParams(route).has("start") ? [recent] : [recent, old]),
  }));
  await page.goto("/app/memory/carried");
  const from = page.getByLabel("From", { exact: true });
  await expect(page.getByText(/is on a recent walk/)).toBeVisible();
  await expect(from).toHaveValue("2026-10-23");
  await from.fill("");
  await expect(page.getByText(/was on an older walk/)).toBeVisible();
  await expect(from).toHaveValue("");
});

test("B092 sends calendar dates and defaults From in the owner's zone", async ({ page }) => {
  await page.clock.setFixedTime(NOW);
  await page.route("**/api/memory/carried?*", (route) => route.fulfill({ json: carried([], null, "Asia/Singapore") }));
  await page.goto("/app/memory/carried");
  const from = page.getByLabel("From", { exact: true });
  const until = page.getByLabel("Until", { exact: true });
  await expect(from).toHaveValue("2026-10-24");
  await from.fill("2026-11-20");
  const read = page.waitForRequest((request) => new URL(request.url()).searchParams.has("end"));
  await until.fill("2026-11-22");
  const params = new URL((await read).url()).searchParams;
  expect(params.get("start")).toBe("2026-11-20");
  expect(params.get("end")).toBe("2026-11-22");
});

// Give the browser a render turn after the held response has arrived.
const renderTurn = (page: Page) => page.evaluate(() => new Promise<void>((done) =>
  requestAnimationFrame(() => requestAnimationFrame(() => done()))));

for (const kind of ["page", "filter"] as const) {
  test(`B093 discards a late ${kind} response after the Chat filter changes`, async ({ page }) => {
    await page.clock.setFixedTime(NOW);
    const initial = status(9, "is on the first list");
    const stale = status(8, "is from the old request");
    const current = status(7, "is from the selected chat");
    const held = Promise.withResolvers<Route>();
    await page.route("**/api/memory/carried?*", (route) => {
      const params = searchParams(route);
      if (params.get("chat_id") === "friends") return route.fulfill({ json: carried([current]) });
      if (params.has("cursor") || params.get("chat_id") === "groups") {
        held.resolve(route);
        return;
      }
      return route.fulfill({ json: carried([initial], initial.id) });
    });

    await page.goto("/app/memory/carried");
    await expect(page.getByText(/is on the first list/)).toBeVisible();
    const chat = page.getByLabel("Chat", { exact: true });
    if (kind === "page") await page.getByRole("button", { name: "Load more" }).click();
    else await chat.selectOption("groups");
    const route = await held.promise;
    await chat.selectOption("friends");
    await expect(page.getByText(/is from the selected chat/)).toBeVisible();

    const late = page.waitForResponse((response) => response.url() === route.request().url());
    await route.fulfill({ json: carried([stale]) });
    await (await late).finished();
    await renderTurn(page);
    await expect(page.getByText(/is from the selected chat/)).toBeVisible();
    await expect(page.getByText(/is from the old request/)).toBeHidden();
  });
}

test("B093 a failed filter cannot paginate the previous Carried listing", async ({ page }) => {
  await page.clock.setFixedTime(NOW);
  const initial = status(9, "is on the first list");
  const current = status(7, "is on the filtered list");
  let filtered = 0;
  await page.route("**/api/memory/carried?*", (route) => {
    const params = searchParams(route);
    expect(params.has("cursor")).toBe(false);
    if (!params.has("chat_id")) return route.fulfill({ json: carried([initial], initial.id) });
    if (++filtered === 1) return route.fulfill({ status: 503 });
    return route.fulfill({ json: carried([current]) });
  });

  await page.goto("/app/memory/carried");
  await expect(page.getByRole("button", { name: "Load more" })).toBeVisible();
  await page.getByLabel("Chat", { exact: true }).selectOption("groups");
  await expect(page.getByText("Couldn't load the Carried history")).toBeVisible();
  await expect(page.getByRole("button", { name: "Load more" })).toBeHidden();
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText(/is on the filtered list/)).toBeVisible();
});

test("B094 shows a classic folder read failure beside the last good listing and retries that folder", async ({ page }) => {
  const entry = (name: string, kind: "dir" | "file") => ({ name, kind, size: null, modified: NOW.toISOString() });
  let attempts = 0;
  await page.route("**/api/files/list?*", (route) => {
    const path = searchParams(route).get("path");
    if (!path) return route.fulfill({ json: { path: "", entries: [entry("reports", "dir")] } });
    expect(path).toBe("reports");
    if (++attempts === 1) return route.fulfill({ status: 404 });
    return route.fulfill({ json: { path, entries: [entry("summary.txt", "file")] } });
  });

  await page.goto("/app/work/files");
  const folder = page.getByRole("button", { name: "reports, folder" });
  await folder.click();
  await expect(page.getByText("Couldn't load the files")).toBeVisible();
  await expect(folder).toBeVisible();
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("button", { name: "summary.txt" })).toBeVisible();
  expect(attempts).toBe(2);
});

test("B101 a late classic Search retry cannot replace a newer query", async ({ page }) => {
  const held = Promise.withResolvers<Route>();
  let attempts = 0;
  await page.route("**/api/search?*", (route) => {
    const query = searchParams(route).get("q");
    if (query === "first") {
      if (++attempts === 1) return route.fulfill({ status: 503 });
      held.resolve(route);
      return;
    }
    return route.fulfill({ json: { query, groups: [] } });
  });

  await page.goto("/app/search?q=first");
  await page.getByRole("button", { name: "Try again" }).click();
  const route = await held.promise;
  const oldSettled = Promise.race([
    page.waitForEvent("requestfinished", (request) => request === route.request()),
    page.waitForEvent("requestfailed", (request) => request === route.request()),
  ]);
  const box = page.locator("#search-page-query");
  await box.fill("second");
  await box.press("Enter");
  await expect(page.getByText("Results for “second”.")).toBeVisible();

  await route.fulfill({ json: { query: "first", groups: [] } });
  await oldSettled;
  await renderTurn(page);
  await expect(box).toHaveValue("second");
  await expect(page.getByText("Results for “second”.")).toBeVisible();
});
