import AxeBuilder from "@axe-core/playwright";
import { test } from "./classic";
import { expect, type Page } from "@playwright/test";
import type { PresenceItem, Upcoming } from "../src/lib/api";

const now = new Date("2026-11-22T20:30:00Z");
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
const coming: Upcoming[] = [
  { at: "2026-11-22T21:45:00Z", when: "21:45", kind: "reminder", text: "Take the laundry out" },
  { at: "2026-11-23T09:30:00Z", when: "Mon 09:30", kind: "checkin", text: "Practise scales" },
];
const events: Upcoming[] = [
  { at: "2026-11-23T08:15:00Z", when: "Mon 08:15", kind: "calendar", text: "Breakfast at the station" },
];
const fixtures: PresenceItem[] = [
  { id: "now", head: "Replying in your DM", detail: "Looking up tomorrow’s train times",
    chips: ["Out climbing this evening", "Back around nine"], link: { label: "Chats", href: "/app/chats" } },
  { id: "coming", rows: coming },
  { id: "today", count: 3, now: 1230, clock: "20:30", sleep: [[0, 450], [1410, 1440]], sleep_label: "Usual sleep 23:30 to 07:30",
    events: [
      { at: "2026-11-22T20:20:00Z", when: "20:20", minute: 1220, kind: "reply", text: "The Saturday train leaves at nine." },
      { at: "2026-11-22T15:45:00Z", when: "15:45", minute: 945, kind: "photo", text: "Sent a photo to you" },
      { at: "2026-11-22T09:10:00Z", when: "09:10", minute: 550, kind: "reply", text: "Replied in Weekend crew" },
    ] },
  { id: "memory", head: "1 question", when: "03:12", meter: { file: "NOTES.md", percent: 87 } },
  { id: "media", count: 3, tiles: [
    { kind: "photo", when: "20:16", label: "Sent a photo to you", src: null },
    { kind: "video_note", when: "17:30", label: "Sent a video note in Weekend crew", src: null },
    { kind: "voice", when: "10:30", label: "Sent a voice note to you", src: null },
  ] },
  { id: "spend", amount: 1.86, cap: 2.5, estimated: true, top: "Studio photos" },
];

const panel = (page: Page) => page.getByRole("region", { name: "Worth a look", exact: true });
const selected = (page: Page) => panel(page).getByRole("tab", { selected: true });

async function homeFixture(page: Page, items: () => PresenceItem[], calendar: Upcoming[] = [], warnings = false) {
  // Read the real fixture once. Every browser poll must be independent of the upstream request and page teardown.
  const response = await page.request.get("/api/home");
  expect(response.ok()).toBeTruthy();
  const data = await response.json();
  await response.dispose();
  await page.route("**/api/home", async (route) => {
    const media = data.surfacing.find((item: PresenceItem) => item.id === "media");
    const photo = media?.tiles.find((tile: { kind: string; src: string | null }) => tile.kind === "photo" && tile.src);
    const surfacing = items().map((item) => item.id === "media" && photo
      ? { ...item, tiles: [{ ...item.tiles[0], src: photo.src }, ...item.tiles.slice(1)] }
      : item);
    await route.fulfill({ json: {
      // These fixtures exercise the original six-pane payload, including pre-day calendar merging.
      // The owner overview and its five-pane rotation are covered in personal-day.spec.ts.
      ...data, day: undefined, surfacing, memory_failed: warnings, daily_cap_reached: warnings, provider_budget: warnings ? "Try again after midnight." : null,
      today: { ...data.today, next_reminder: { when: "21:45", text: "Take the laundry out" } },
    } });
  });
  await page.route("**/api/home/calendar", (route) => route.fulfill({ json: { events: calendar } }));
}

for (const [device, viewport] of Object.entries(viewports)) {
  for (const colorScheme of ["light", "dark"] as const) {
    test.describe(`${device} ${colorScheme}`, () => {
      test.use({ viewport, colorScheme, reducedMotion: "reduce" });

      for (const count of [0, 1, 6]) {
        test(`Home Presence screen with ${count} items`, async ({ page }) => {
          const violations: string[] = [];
          page.on("pageerror", (error) => violations.push(error.message));
          page.on("console", (message) => {
            if (/Content Security Policy|Refused to/i.test(message.text())) violations.push(message.text());
          });
          await page.clock.setFixedTime(now);
          await homeFixture(page, () => count === 1 ? [fixtures[2]] : fixtures.slice(0, count), count === 6 ? events : []);
          const calendar = page.waitForResponse("**/api/home/calendar");
          await page.goto("/app/today");
          await calendar;
          await expect(page.getByRole("heading", { name: "Good evening." })).toBeVisible();
          await expect(page.locator("#goals-title")).toHaveText("Goals");
          await expect(panel(page)).toHaveCount(count ? 1 : 0);
          await expect(panel(page).getByRole("tab")).toHaveCount(count > 1 ? count : 0);
          await expect(panel(page).getByRole("button", { name: "Play rotation" })).toHaveCount(count > 1 ? 1 : 0);
          const atAGlance = page.locator('[aria-labelledby="today-title"]');
          await expect(atAGlance.getByText("Take the laundry out")).toHaveCount(count === 6 ? 0 : 1);
          await page.evaluate(() => document.fonts.ready);
          expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(viewport.width);
          await expect(page).toHaveScreenshot(`home-presence-${count}-${device}-${colorScheme}.png`, {
            mask: [page.locator("[data-clock]")],
          });
          const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
          expect(axe.violations.map((issue) => issue.id)).toEqual([]);
          expect(violations).toEqual([]);
        });
      }
    });
  }
}

test("Presence rotates after 10 seconds of visible, unheld time and preserves selection across Home refreshes", async ({ page }) => {
  await page.setViewportSize(viewports.desktop);
  // An installed clock still advances between runFor calls. Freeze it before Home mounts so Playwright
  // input, network and assertion latency never count towards the carousel's visible dwell time.
  await page.clock.install({ time: new Date(now.getTime() - 60_000) });
  await page.clock.pauseAt(now);
  let items = fixtures;
  await homeFixture(page, () => items);
  await page.goto("/app/today");
  await expect(selected(page)).toHaveAccessibleName("Right now");
  await expect(panel(page).locator("[aria-live]")).toHaveAttribute("aria-live", "off");
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.runFor(11000);
  await expect(selected(page)).toHaveAccessibleName("Right now");
  await page.evaluate(() => {
    Reflect.deleteProperty(document, "hidden");
    Reflect.deleteProperty(document, "visibilityState");
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.runFor(4000);
  await panel(page).hover();
  items = fixtures.map((item) => item.id === "now" ? { ...item, detail: "Refreshed while hovered" } : item);
  await page.clock.runFor(15010);
  await expect(panel(page).getByRole("tabpanel")).toContainText("Refreshed while hovered");
  await expect(selected(page)).toHaveAccessibleName("Right now");
  await page.mouse.move(0, 0);
  await page.clock.runFor(5900);
  await expect(selected(page)).toHaveAccessibleName("Right now");
  await page.clock.runFor(250);
  await expect(selected(page)).toHaveAccessibleName("Coming up");
  await selected(page).focus();
  await page.mouse.move(0, 0);
  await page.clock.runFor(10500);
  await expect(selected(page)).toHaveAccessibleName("Coming up");
  await selected(page).press("ArrowRight");
  await expect(selected(page)).toHaveAccessibleName("Today so far");
  await expect(selected(page)).toBeFocused();
  await expect(panel(page).getByRole("tabpanel")).toHaveCount(1);
  await expect(panel(page).locator("[role=tabpanel][inert]")).toHaveCount(5);
  await expect(panel(page).locator("[aria-live]")).toHaveAttribute("aria-live", "polite");
  await expect(panel(page).locator("[aria-live]")).toContainText("Today so far, 3 of 6");
  await selected(page).press("End");
  await expect(selected(page)).toHaveAccessibleName("Spend");
  await selected(page).press("Home");
  await selected(page).press("ArrowLeft");
  await expect(selected(page)).toHaveAccessibleName("Spend");
  items = fixtures.map((item) => item.id === "spend" ? { ...item, top: "Updated spend" } : item);
  await page.clock.runFor(15010);
  await expect(panel(page).getByRole("tabpanel")).toContainText("Updated spend");
  await expect(selected(page)).toHaveAccessibleName("Spend");
  items = fixtures.slice(0, -1);
  await page.clock.runFor(15010);
  await expect(selected(page)).toHaveAccessibleName("Right now");
  await expect(panel(page).getByRole("button", { name: "Play rotation" })).toBeVisible();
});

test("reduced motion starts stopped, Calendar merges into Coming up and warnings stay above Presence", async ({ page }) => {
  await page.setViewportSize(viewports.desktop);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await homeFixture(page, () => fixtures.filter((item) => item.id !== "spend"), events, true);
  const calendar = page.waitForResponse("**/api/home/calendar");
  await page.goto("/app/today");
  await calendar;
  await expect(panel(page).getByRole("button", { name: "Play rotation" })).toBeVisible();
  await expect(panel(page).getByRole("tab", { name: "Spend" })).toHaveCount(0);
  await expect(page.getByRole("alert").filter({ hasText: /budget reached|cap reached|check failed/ })).toHaveCount(3);
  await panel(page).getByRole("tab", { name: "Coming up" }).click();
  const pane = panel(page).getByRole("tabpanel");
  await expect(pane.getByRole("listitem")).toHaveText([
    /Take the laundry out/, /Breakfast at the station/, /Practise scales/,
  ]);
  await expect(pane).toHaveCSS("transition-duration", "0s, 0s, 0s");
  await panel(page).getByRole("tab", { name: "Memory health" }).click();
  await expect(panel(page).getByRole("meter")).toHaveAttribute("aria-valuenow", "87");
  await panel(page).getByRole("tab", { name: "Sent today" }).click();
  await expect(panel(page).getByRole("img", { name: "Sent a photo to you" })).toBeVisible();
  await expect(panel(page).getByRole("link", { name: "Library" })).toHaveAttribute("href", "/app/work/library");
  await panel(page).getByRole("button", { name: "Play rotation" }).click();
  await expect(panel(page).getByRole("button", { name: "Pause rotation" })).toBeVisible();
});

test.describe("touch Presence", () => {
  test.use({ viewport: viewports.phone, hasTouch: true, reducedMotion: "reduce" });
  test("tap pins a glyph tooltip and the phone pane swipes to the next tab", async ({ page }) => {
    await homeFixture(page, () => fixtures);
    await page.goto("/app/today");
    const comingUp = panel(page).getByRole("tab", { name: "Coming up" });
    await comingUp.tap();
    const tooltip = page.locator("[data-slot=tooltip-content]");
    await expect(tooltip).toContainText("Reminders, calendar events and check-ins");
    await page.keyboard.press("Escape");
    await expect(tooltip).toBeHidden();
    // Safari can report a touch click as a MouseEvent, even though pointerdown reported touch.
    await comingUp.evaluate((element) => {
      element.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, pointerType: "touch" }));
      element.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
    });
    await expect(tooltip).toContainText("Reminders, calendar events and check-ins");
    await page.keyboard.press("Escape");
    await expect(tooltip).toBeHidden();
    await expect(panel(page).getByRole("link", { name: /Take the laundry out/ })).toBeVisible();
    const current = panel(page).getByRole("tabpanel");
    await current.evaluate((element) => {
      const point = (clientX: number, clientY: number) => new Touch({ identifier: 1, target: element, clientX, clientY });
      element.dispatchEvent(new TouchEvent("touchstart", { bubbles: true, touches: [point(240, 50)] }));
      element.dispatchEvent(new TouchEvent("touchend", { bubbles: true, changedTouches: [point(140, 55)] }));
    });
    await expect(selected(page)).toHaveAccessibleName("Today so far");
  });
});
