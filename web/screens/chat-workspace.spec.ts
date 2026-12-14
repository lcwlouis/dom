import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Route } from "@playwright/test";
import { PREVIEW_PORT as PORT } from "./preview";

// Chat in the new look (ChatWorkspace.svelte), against the preview's fictional Dom: the owner's DM, the group
// "Weekend crew" (-4001) and the DM's side thread off "Are we still on for board games on Friday?" (thread -1).

const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
const GROUP = -4001;
const lookOn = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));

async function watch(page: Page) {
  const problems: string[] = [];
  page.on("console", (message) => {
    if (/Content Security Policy|Refused to/i.test(message.text())) problems.push(message.text());
  });
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.host !== `127.0.0.1:${PORT}`) problems.push(`external request: ${url.origin}`);
  });
  return problems;
}

/** Every write the page makes to a chat, recorded; none reaches the preview unless `pass`. */
async function writes(page: Page) {
  const sent: { path: string; body: Record<string, unknown> }[] = [];
  for (const path of ["/api/talk/send", "/api/talk/note"]) {
    await page.route(`**${path}`, async (route) => {
      sent.push({ path, body: route.request().postDataJSON() });
      await route.fulfill({ status: 500, json: { detail: "This test sends nothing." } });
    });
  }
  return sent;
}

const rooms = (page: Page) => page.getByRole("navigation", { name: "Chats" });
const room = (page: Page, name: RegExp) => rooms(page).getByRole("link", { name });
const dmDraft = (page: Page) => page.locator("#talk-draft");
const groupNote = (page: Page) => page.locator("#talk-note");
const sideDraft = (page: Page) => page.locator("#side-draft");

for (const [device, viewport] of Object.entries(viewports)) {
  for (const scheme of ["light", "dark"] as const) {
    test.describe(`${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme, reducedMotion: "reduce" });

      test("chat-workspace", async ({ page }) => {
        const problems = await watch(page);
        await lookOn(page);
        await page.clock.setFixedTime(PREVIEW_NOW);
        await page.goto("/app");
        await expect(page.getByRole("heading", { level: 1, name: "Dom" })).toBeAttached();
        await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
        await expect(page.getByText("Goes to your Telegram DM with Dom, as if you typed it there.")).toBeVisible();
        // A phone shows the conversation alone; a wide screen has the rooms beside it.
        await expect(rooms(page)).toBeVisible({ visible: device === "desktop" });
        await page.waitForLoadState("networkidle");
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await expect(page).toHaveScreenshot(`chat-workspace-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")] });
        const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        expect(axe.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
        expect(problems).toEqual([]);
      });

      test("chat-workspace-thread", async ({ page }) => {
        const problems = await watch(page);
        await lookOn(page);
        await page.clock.setFixedTime(PREVIEW_NOW);
        await page.goto("/app?thread=-1");
        const thread = page.getByRole("log", { name: /^Side thread/ });
        await expect(thread.getByText("Chips and the good salsa. There'll be six of you.")).toBeVisible();
        await expect(page.locator("[data-thread-anchor]")).toContainText("Are we still on for board games on Friday?");
        await expect(page.getByText("Goes to your Telegram DM as a reply in this side thread.")).toBeVisible();
        await page.waitForLoadState("networkidle");
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await expect(page).toHaveScreenshot(`chat-workspace-thread-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")] });
        const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        expect(axe.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
        expect(problems).toEqual([]);
      });
    });
  }
}

test.describe("chat workspace drafts and sends", () => {
  test.use({ viewport: viewports.desktop });

  test("a draft in each mode stays its own across two switches, and nothing is sent", async ({ page }) => {
    await lookOn(page);
    const sent = await writes(page);
    await page.goto("/app");
    await dmDraft(page).fill("Draft for the DM");

    await room(page, /^Weekend crew/).click();
    await expect(page).toHaveURL(new RegExp(`[?&]chat=${GROUP}\\b`));
    await expect(groupNote(page)).toBeEnabled();
    await expect(groupNote(page)).toBeFocused(); // focus lands in the composer after a switch
    await expect(page.getByText("Only Dom sees this, on his next turn in Weekend crew. Nothing is posted in the chat.")).toBeVisible();
    await groupNote(page).fill("Draft for the group");

    await room(page, /^Dom/).click();
    await expect(dmDraft(page)).toHaveValue("Draft for the DM");
    await page.getByRole("button", { name: /^Side thread · 2 messages/ }).click();
    await expect(sideDraft(page)).toBeEnabled();
    await sideDraft(page).fill("Draft for the side thread");

    // Switch twice more: each destination still has its own. At this width the open thread takes the list's place,
    // so Escape closes it first.
    for (let round = 0; round < 2; round++) {
      await page.keyboard.press("Escape");
      await expect(dmDraft(page)).toBeFocused();
      await room(page, /^Weekend crew/).click();
      await expect(groupNote(page)).toHaveValue("Draft for the group");
      await expect(page.locator("#side-draft")).toHaveCount(0);
      await room(page, /^Dom/).click();
      await expect(dmDraft(page)).toHaveValue("Draft for the DM");
      await page.getByRole("button", { name: /^Side thread · 2 messages/ }).click();
      await expect(sideDraft(page)).toHaveValue("Draft for the side thread");
    }
    expect(sent).toEqual([]);
  });

  test("a group note goes to the note route only, never the DM's send", async ({ page }) => {
    await lookOn(page);
    const posts: { path: string; body: unknown }[] = [];
    await page.route("**/api/talk/send", async (route) => {
      posts.push({ path: "send", body: route.request().postDataJSON() });
      await route.fulfill({ status: 500, json: { detail: "never" } });
    });
    await page.route("**/api/talk/note", async (route) => {
      posts.push({ path: "note", body: route.request().postDataJSON() });
      await route.fulfill({ json: { message: "Dom will see that note on his next turn in Weekend crew.", id: 1 } });
    });
    await page.goto(`/app?chat=${GROUP}`);
    await expect(page.getByRole("textbox", { name: "Private note for Dom in Weekend crew" })).toBeEnabled();
    await groupNote(page).fill("Context for the next turn");
    await groupNote(page).press("Enter");
    await expect(groupNote(page)).toHaveValue("");
    await expect(page.locator("[data-composer-status]")).toHaveText("Dom will see that note on his next turn in Weekend crew.");
    expect(posts).toEqual([{ path: "note", body: { chat_id: GROUP, text: "Context for the next turn" } }]);
  });

  test("changing chats during a load ignores the late answer", async ({ page }) => {
    await lookOn(page);
    let held: Route | null = null;
    await page.route(`**/api/talk?chat=${GROUP}*`, async (route) => {
      if (new URL(route.request().url()).searchParams.has("after")) return route.continue();
      held = route; // left unanswered until the owner has moved on
    });
    await page.goto(`/app?chat=${GROUP}`);
    await expect.poll(() => held !== null).toBe(true);
    // Still loading the group: switch to the DM, then let the group's answer arrive.
    await room(page, /^Dom/).click();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
    await (held as Route | null)?.continue().catch(() => {});
    await page.waitForTimeout(300);
    await expect(page.getByRole("log", { name: "Conversation in Weekend crew" })).toHaveCount(0);
    await expect(page.getByRole("log").getByText("Out tonight, they'll catch up tomorrow.")).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 2, name: "Dom", exact: true })).toBeVisible();
  });

  test("a failed send keeps the draft and names where it was going", async ({ page }) => {
    await lookOn(page);
    let calls = 0;
    await page.route("**/api/talk/send", async (route) => {
      calls += 1;
      await route.fulfill({ status: 400, json: { detail: "A message can be 4096 characters at most." } });
    });
    await page.goto("/app");
    await dmDraft(page).fill("Please keep me");
    await dmDraft(page).press("Enter");
    const alert = page.getByRole("alert").filter({ hasText: "Not sent to your Telegram DM with Dom" });
    await expect(alert).toContainText("A message can be 4096 characters at most. Your draft is kept.");
    await expect(dmDraft(page)).toHaveValue("Please keep me");
    expect(calls).toBe(1);
    await alert.getByRole("button", { name: "Try again" }).click();
    await expect.poll(() => calls).toBe(2);
    await expect(dmDraft(page)).toHaveValue("Please keep me");
  });

  test("a send whose answer was lost is never sent again by itself", async ({ page }) => {
    await lookOn(page);
    let calls = 0;
    await page.route("**/api/talk/send", async (route) => {
      calls += 1;
      await route.abort("connectionreset");
    });
    await page.goto("/app");
    await dmDraft(page).fill("Did this go?");
    await dmDraft(page).press("Enter");
    const alert = page.getByRole("alert").filter({ hasText: "may or may not have reached your Telegram DM with Dom" });
    await expect(alert).toBeVisible();
    await expect(dmDraft(page)).toHaveValue("Did this go?");
    await page.waitForTimeout(1500);
    expect(calls).toBe(1);
    await expect(alert.getByRole("button", { name: "Send it again" })).toBeVisible();
  });

  test("an acknowledgement clears only the text that was sent", async ({ page }) => {
    await lookOn(page);
    let answer: () => void = () => {};
    const bodies: unknown[] = [];
    await page.route("**/api/talk/send", async (route) => {
      bodies.push(route.request().postDataJSON());
      await new Promise<void>((done) => (answer = done));
      await route.fulfill({ json: { msg_id: 999, command: false, thread: null } });
    });
    await page.goto("/app");
    await dmDraft(page).fill("first part");
    await dmDraft(page).press("Enter");
    await expect.poll(() => bodies.length).toBe(1);
    await dmDraft(page).pressSequentially(" and the rest");
    answer();
    await expect(dmDraft(page)).toHaveValue("and the rest");
    expect(bodies).toEqual([{ text: "first part" }]);
  });

  test("a side thread's anchor stays in view while its log scrolls", async ({ page }) => {
    await lookOn(page);
    await page.route("**/api/talk?thread=-1*", async (route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.has("after") || url.searchParams.has("before")) return route.continue();
      const response = await route.fetch();
      const data = await response.json();
      const base = data.messages[0];
      data.messages = Array.from({ length: 40 }, (_, index) => ({ ...base, id: 9000 + index, msg_id: 9000 + index, text: `Sample line ${index + 1}` }));
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app?thread=-1");
    const log = page.getByRole("log", { name: /^Side thread/ });
    await expect(log.getByText("Sample line 40", { exact: true })).toBeVisible();
    const anchor = page.locator("[data-thread-anchor]");
    await expect(anchor).toBeInViewport();
    await log.evaluate((element) => element.scrollTo({ top: 0 }));
    await expect(log.getByText("Sample line 1", { exact: true })).toBeVisible();
    await expect(anchor).toBeInViewport();
    await log.evaluate((element) => element.scrollTo({ top: element.scrollHeight }));
    await expect(anchor).toBeInViewport();
    await expect(anchor).toContainText("Are we still on for board games on Friday?");
  });

  test("a side thread whose message is gone keeps the draft and says why", async ({ page }) => {
    await lookOn(page);
    const sent = await writes(page);
    await page.goto("/app?side=71");
    await expect(sideDraft(page)).toBeEnabled();
    await sideDraft(page).fill("About a message that goes away");
    await page.keyboard.press("Escape");
    await expect(dmDraft(page)).toBeFocused(); // Escape closes the thread and puts the owner back in the composer
    await page.route("**/api/talk?side_from=71*", (route) => route.fulfill({ status: 404, json: { detail: "No such message in your DM's main chat." } }));
    await page.goBack();
    await expect(page).toHaveURL(/[?&]side=71\b/);
    await expect(page.locator("[data-composer-blocked]")).toHaveText(
      "The message this side thread started from is gone, so nothing can be sent here. Your draft is kept.",
    );
    await expect(sideDraft(page)).toHaveValue("About a message that goes away");
    await expect(sideDraft(page)).toBeDisabled();
    expect(sent).toEqual([]);
  });

  test("trace says only what was recorded", async ({ page }) => {
    await lookOn(page);
    await page.goto("/app");
    const trace = page.getByRole("button", { name: "Trace" });
    await expect(trace).toHaveAttribute("aria-pressed", "false");
    await trace.click();
    await expect(page).toHaveURL(/[?&]trace=1\b/);
    await expect(page.getByRole("button", { name: "Trace" })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByText("Stayed quiet")).toHaveCount(0);
  });
});

test.describe("chat workspace on a phone", () => {
  test.use({ viewport: viewports.phone });

  test("Back restores the pane before, with its draft and focus", async ({ page }) => {
    await lookOn(page);
    const sent = await writes(page);
    await page.goto("/app");
    await dmDraft(page).fill("Phone draft");
    await page.getByRole("button", { name: "All chats" }).click();
    await expect(rooms(page)).toBeVisible();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeHidden();
    await room(page, /^Dom/).click();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
    await expect(dmDraft(page)).toHaveValue("Phone draft");
    await expect(dmDraft(page)).toBeFocused();

    // A side thread takes the screen; closing it returns to the conversation as it was.
    await page.getByRole("button", { name: /^Side thread · 2 messages/ }).click();
    await expect(page.getByRole("log", { name: /^Side thread/ })).toBeVisible();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeHidden();
    await sideDraft(page).fill("Phone side draft");
    await page.getByRole("button", { name: "Close the side thread" }).click();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
    await expect(dmDraft(page)).toHaveValue("Phone draft");
    await page.goBack();
    await expect(sideDraft(page)).toHaveValue("Phone side draft");
    expect(sent).toEqual([]);
  });
});

test.describe("classic look", () => {
  test.use({ viewport: viewports.desktop });

  test("Chat is unchanged with the switch off", async ({ page }) => {
    await page.addInitScript(() => localStorage.removeItem("dom-look"));
    await page.goto("/app");
    await expect(page.getByRole("heading", { level: 1, name: "Dom" })).toBeVisible();
    await expect(page.locator("[data-chat-workspace]")).toHaveCount(0);
    await expect(page.locator("[data-look=new]")).toHaveCount(0);
    await expect(page.getByRole("switch", { name: "Trace" })).toBeVisible();
    await expect(page.getByRole("complementary", { name: "Chat info" })).toBeVisible();
    await expect(dmDraft(page)).toHaveAttribute("placeholder", "Message Dom");
    await expect(page.getByText("Goes to your Telegram DM with Dom, as if you typed it there.")).toHaveCount(0);
    await page.goto(`/app?chat=${GROUP}`);
    await expect(groupNote(page)).toHaveAttribute("placeholder", "A note only Dom sees");
    await expect(page.getByRole("textbox", { name: "Note for Dom in Weekend crew" })).toBeVisible();
  });
});
