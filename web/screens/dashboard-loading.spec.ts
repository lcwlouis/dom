import { expect, test, type Page } from "@playwright/test";

function reads(page: Page) {
  const paths: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/") && request.method() === "GET") paths.push(path);
  });
  return paths;
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
});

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
