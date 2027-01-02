import { test } from "./classic";
import { expect, type Page, type Route } from "@playwright/test";
import { LAYERED_PORT } from "./preview";

// The 11 Dec live sweep's dashboard items (G-3, R4-9, F-8 to F-11), against the fictional preview. Each test patches
// one read the way Dev's data had it, so the fixtures the other screens share stay as they are.
const phone = { width: 390, height: 844 } as const;
test.use({ viewport: phone });

/** Answer `path` with the preview's own JSON, changed by `edit`. */
async function patch<T>(page: Page, path: string, edit: (data: T) => void) {
  await page.route((url) => url.pathname === path, async (route: Route) => {
    const response = await route.fetch();
    const data = (await response.json()) as T;
    edit(data);
    await route.fulfill({ response, json: data });
  });
}

const main = (page: Page) => page.getByRole("main");

test("G-3: reminder times read one way, with the year only when it is far off", async ({ page }) => {
  type Reminders = { reminders: Record<string, unknown>[] };
  const row = (id: string, text: string, due_at: string) => ({
    id, text, due: due_at.slice(0, 16).replace("T", " "), due_at, importance: "normal", repeat: "", status: "active",
    undeliverable: false, created_at: "2026-11-20T09:00:00+00:00", needs_time: false,
  });
  await patch<Reminders>(page, "/api/work/reminders", (data) => {
    data.reminders = [
      row("r91", "Glass Harbour check-in", "2026-12-26T12:00:00+00:00"),
      row("r92", "Paper Moon check-in", "2027-01-07T11:00:00+00:00"),
      row("r93", "Renew the passport", "2027-08-01T01:00:00+00:00"),
    ];
  });
  await page.goto("/app/work/reminders");
  const times = page.getByRole("list", { name: "Upcoming" }).locator("time");
  await expect(times).toHaveText(["Sat 26 Dec, 12:00", "Thu 7 Jan, 11:00", "Sun 1 Aug 2027, 01:00"]);
});

test("G-3: the presence pane's spoken line never ends in two full stops", async ({ page }) => {
  type Home = { surfacing: { id: string; events?: { text: string }[] }[] };
  await patch<Home>(page, "/api/home", (data) => {
    data.surfacing = data.surfacing.filter((item) => item.id === "today"); // the one pane, so its line is spoken
    for (const event of data.surfacing[0].events ?? []) event.text = "so this is a new one.";
  });
  await page.goto("/app/today");
  await expect(main(page).getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByText("so this is a new one.", { exact: false }).first()).toBeAttached();
  expect(await page.evaluate(() => document.body.textContent ?? "")).not.toContain("..");
});

test("R4-9: the network guard line says it is the last task's check, not a status from now", async ({ page }) => {
  type Own = { guard: Record<string, unknown> | null };
  await patch<Own>(page, "/api/work/own", (data) => {
    data.guard = { ok: false, at: "Sat 21 Nov 18:02", detail: "the sandbox can reach 192.0.2.1:22" };
  });
  await page.goto("/app/work/own-work");
  const line = main(page).getByRole("alert");
  await expect(line).toContainText("His last task was held back (Sat 21 Nov 18:02)");
  await expect(line).toContainText("He checks again before each task.");
  await expect(line).not.toContainText("paused");
});

test("F-11: a task held by the network guard says so in plain words", async ({ page }) => {
  type Own = { tasks: Record<string, unknown>[]; guard: Record<string, unknown> | null };
  await patch<Own>(page, "/api/work/own", (data) => {
    data.guard = { ok: false, at: "Sat 21 Nov 18:02", detail: "192.0.2.1:22 does not answer" };
    Object.assign(data.tasks[0], { status: "refused", result: "", error: "network guard not verified: 192.0.2.1:22 does not answer from the Docker host either, so its timeout proves nothing" });
  });
  await page.goto("/app/work");
  await expect(main(page).getByText("Couldn't confirm the sandbox is cut off from your home network").first()).toBeVisible();
  await expect(main(page)).not.toContainText("192.0.2.1");
  await expect(main(page)).not.toContainText("network guard not verified");
});

test("F-9: an owner message with no answer stands out in the turn log", async ({ page }) => {
  type Turns = { turns: { outcome: string; title: string }[] };
  await patch<Turns>(page, "/api/system/turns", (data) => {
    data.turns.find((turn) => turn.title === "Your DM")!.outcome = "No answer: marked seen 👀";
  });
  await page.goto("/app/system/turns");
  const row = main(page).getByRole("listitem").filter({ hasText: "No answer: marked seen 👀" });
  await expect(row).toContainText("Not answered");
  await expect(row).not.toContainText("Done");
});

test("F-11: Waiting shows no proposal ids", async ({ page }) => {
  await page.goto("/app/waiting");
  await expect(main(page).getByRole("button", { name: /^Approve/ }).first()).toBeVisible();
  const text = (await main(page).textContent()) ?? "";
  expect(text).not.toMatch(/#p[0-9a-f]{6,}|· #\d+/);
  await expect(main(page).getByRole("button", { name: /^Approve #/ })).toHaveCount(0);
});

test("F-11: Setup links a row's help instead of printing a docs path", async ({ page }) => {
  type Setup = { rows: { id: string; status: string; docs: string }[] };
  await patch<Setup>(page, "/api/setup", (data) => {
    const row = data.rows.find((item) => item.id === "jobs") ?? data.rows[0];
    Object.assign(row, { status: "attention", docs: "docs/guides/troubleshooting.md#jobs.prereq" });
  });
  await page.goto("/app/system/setup");
  // A cold checklist already shows Jobs while the second, patched read is still in flight.
  // Check the help link on the completed checklist, which also covers a warm first read.
  await expect(main(page).getByRole("button", { name: "Check Plugins" })).toBeVisible();
  const help = main(page).getByRole("link", { name: "What this means for Scheduled jobs" });
  await expect(help).toHaveAttribute("href", "https://github.com/lcwlouis/dom/blob/main/docs/guides/troubleshooting.md#jobs.prereq");
  await expect(main(page)).not.toContainText("docs/guides/troubleshooting.md");
});

test("F-11: a follow-up in your own DM reads without a \"You:\" in front", async ({ page }) => {
  type Between = { items: Record<string, unknown>[] };
  await patch<Between>(page, "/api/between-chats", (data) => {
    data.items.unshift({
      id: 991, kind: "follow_up", what: "Ask how the Suntec lunch went", who: "You", source: "Your DM",
      source_scope: "owner_dm", chat_id: 1, source_msg_id: 5, target: "Your DM", due: "14 Dec 14:00",
      why: "noticed by the memory pass", state: "open", state_label: "Will check back", drop_reason: "", shadow: false,
      at: "11 Dec 07:55", updated_at: "11 Dec 07:55", deliveries: [],
    });
  });
  await page.goto("/app/today/between");
  await expect(main(page).getByText("Ask how the Suntec lunch went", { exact: true })).toBeVisible();
  await expect(main(page)).not.toContainText("You: Ask how");
});

test.describe("layered memory", () => {
  test.use({ baseURL: `http://127.0.0.1:${LAYERED_PORT}` });

  test("F-8: coming back to Memory shows what it showed, with no skeleton", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto("/app/memory");
    await expect(page.getByText("Always in mind", { exact: true })).toBeVisible();
    await page.getByRole("navigation", { name: "Library pages" }).getByRole("link", { name: /^Briefs/ }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Briefs" })).toBeVisible();
    await page.evaluate(() => {
      (window as unknown as { skeleton: boolean }).skeleton = false;
      new MutationObserver(() => {
        if (document.querySelector("[data-skeleton]")) (window as unknown as { skeleton: boolean }).skeleton = true;
      }).observe(document.body, { childList: true, subtree: true });
    });
    await page.getByRole("navigation", { name: "Library pages" }).getByRole("link", { name: /^Memory/ }).click();
    await expect(page.getByText("Always in mind", { exact: true })).toBeVisible();
    await page.waitForTimeout(500);
    expect(await page.evaluate(() => (window as unknown as { skeleton: boolean }).skeleton)).toBe(false);
  });

  test("F-10: a topic's page is named as a page, never \"mugs's\"", async ({ page }) => {
    type Inbox = { items: { fact: Record<string, unknown> | null }[] };
    await patch<Inbox>(page, "/api/memory/layered/inbox", (data) => {
      const item = data.items.find((entry) => entry.fact);
      if (item?.fact) Object.assign(item.fact, { page_kind: "topic", page_label: "Glaze 20 test mugs" });
    });
    await page.goto("/app/memory/inbox");
    await expect(main(page).getByText("Now on the Glaze 20 test mugs page").first()).toBeVisible();
    await expect(main(page)).not.toContainText("mugs's");
  });
});

test("0.17: what Dom started is rated, and taken back, on Between chats", async ({ page }) => {
  const message = { id: 7, kind: "opener", chat: '"Book club"', text: "who picked the last one again?", at: "11 Dec 07:55", verdict: null as string | null };
  type Between = { started: (typeof message)[] };
  await patch<Between>(page, "/api/between-chats", (data) => {
    data.started = [message];
  });
  const sent: unknown[] = [];
  await page.route("**/api/between-chats/started", async (route) => {
    const body = route.request().postDataJSON();
    sent.push(body);
    message.verdict = body.verdict;
    const view = await (await page.request.get("/api/between-chats")).json();
    await route.fulfill({ json: { ok: true, message: "Kept.", ...view, started: [message] } });
  });
  await page.goto("/app/today/between");
  const section = main(page).getByRole("region", { name: "Messages Dom started" });
  await expect(section).toContainText("who picked the last one again?");
  const notThis = section.getByRole("button", { name: "Not this" });
  await expect(notThis).toHaveAttribute("aria-pressed", "false");
  await notThis.click();
  await expect(notThis).toHaveAttribute("aria-pressed", "true");
  await notThis.click();
  await expect(notThis).toHaveAttribute("aria-pressed", "false");
  expect(sent).toEqual([{ id: 7, verdict: "not_this" }, { id: 7, verdict: null }]);
});

test("a chat that asked Dom to be quiet is listed on Between chats, and the pause lifted", async ({ page }) => {
  const pause = { chat_id: -1001, chat: '"Book club"', until: "14 Dec 07:55", asked: "dom, stop texting us" };
  type Between = { quiet: (typeof pause)[] };
  await patch<Between>(page, "/api/between-chats", (data) => {
    data.quiet = [pause];
  });
  const sent: unknown[] = [];
  await page.route("**/api/between-chats/quiet/lift", async (route) => {
    sent.push(route.request().postDataJSON());
    const view = await (await page.request.get("/api/between-chats")).json();
    await route.fulfill({ json: { ok: true, message: "Lifted.", ...view, quiet: [] } });
  });
  await page.goto("/app/today/between");
  const section = main(page).getByRole("region", { name: "Asked to be quiet" });
  await expect(section).toContainText("stop texting us");
  await section.getByRole("button", { name: 'Let him text first in "Book club" again' }).click();
  await expect(section).toHaveCount(0);
  expect(sent).toEqual([{ chat_id: -1001 }]);
});
