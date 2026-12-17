import AxeBuilder from "@axe-core/playwright";
import { test } from "./classic";
import { expect, type Page } from "@playwright/test";
import { PREVIEW_PORT as PORT } from "./preview";

// Side threads on the chat page (docs/superpowers/specs/2026-12-08-side-threads.md), against the preview's owner DM:
// a side thread off "Are we still on for board games on Friday?" (tests/web_preview.py seed_talk).

const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
const ANCHOR = "Are we still on for board games on Friday?";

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

for (const [device, viewport] of Object.entries(viewports)) {
  for (const scheme of ["light", "dark"] as const) {
    test.describe(`${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme, reducedMotion: "reduce" });

      test("talk-side-thread", async ({ page }) => {
        const problems = await watch(page);
        await page.clock.setFixedTime(PREVIEW_NOW);
        await page.goto("/app?thread=-1");
        await expect(page.getByRole("heading", { level: 1, name: "Dom" })).toBeAttached();
        const thread = page.getByRole("log", { name: `Side thread: ${ANCHOR}` });
        await expect(thread.getByText("Chips and the good salsa. There'll be six of you.")).toBeVisible();
        await expect(thread.getByText("Bringing chips and salsa for six")).toBeVisible();
        // A wide screen keeps the conversation beside the thread; a phone gives the thread the screen.
        await expect(page.getByRole("log", { name: "Conversation with Dom" })).toHaveCount(device === "desktop" ? 1 : 0);
        await page.waitForLoadState("networkidle");
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await expect(page).toHaveScreenshot(`talk-side-thread-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")] });
        const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        expect(axe.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
        expect(problems).toEqual([]);
      });
    });
  }
}

test.describe("side threads under the CSP", () => {
  test("desktop: start one from a message, and the first message makes it", async ({ page }) => {
    await page.setViewportSize(viewports.desktop);
    const problems = await watch(page);
    const sent: unknown[] = [];
    await page.route("**/api/talk/send", async (route) => {
      sent.push(route.request().postDataJSON());
      await route.fulfill({ json: { msg_id: 99, command: false, thread: -1 } });
    });
    await page.goto("/app");
    const main = page.getByRole("log", { name: "Conversation with Dom" });
    const anchor = main.getByRole("listitem").filter({ hasText: "Yes! Alex is bringing the new one with the trains." });
    await anchor.hover();
    await anchor.getByRole("button", { name: /^Start a side thread from “Yes! Alex is bringing/ }).click();
    await expect(page).toHaveURL(/[?&]side=71\b/);
    const panel = page.getByRole("log", { name: /^Side thread/ });
    await expect(panel.getByText("Started from")).toBeVisible();
    await expect(panel.getByText("Yes! Alex is bringing the new one with the trains.")).toBeVisible();
    await page.getByRole("textbox", { name: "Message to Dom in this side thread" }).fill("which one is it?");
    await page.keyboard.press("Enter");
    await expect.poll(() => sent).toEqual([{ text: "which one is it?", side_from: 71 }]);
    // The address names the thread now, in place, and the panel opens it.
    await expect(page).toHaveURL(/[?&]thread=-1\b/);
    await expect(page.getByRole("log", { name: `Side thread: ${ANCHOR}` })).toBeVisible();
    // Close returns to the chat and its info.
    await page.getByRole("button", { name: "Close the side thread" }).click();
    await expect(page.getByRole("complementary", { name: "Chat info" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("phone: a chip opens its thread in the conversation's place, and Back returns", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    const chip = page.getByRole("button", { name: /^Side thread · 2 messages/ });
    await chip.click();
    await expect(page).toHaveURL(/[?&]thread=-1\b/);
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toHaveCount(0);
    await expect(page.getByRole("textbox", { name: "Message to Dom in this side thread" })).toBeVisible();
    await page.getByRole("button", { name: "Back to the chat" }).click();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
    await expect(page).not.toHaveURL(/thread=/);
    expect(problems).toEqual([]);
  });
});
