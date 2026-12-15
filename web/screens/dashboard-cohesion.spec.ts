import { expect, test } from "@playwright/test";

for (const [width, height] of [[1280, 760], [1440, 800], [768, 900], [375, 568], [390, 600]]) {
  for (const scheme of ["light", "dark"] as const) {
    test(`dashboard layout ${width} ${scheme}`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
      await page.addInitScript(() => {
        localStorage.setItem("dom-look", "new");
        localStorage.setItem("dom-sidebar", "collapsed");
      });
      await page.clock.setFixedTime(new Date("2026-11-22T20:30:00Z"));
      const capture = async (name: string) => {
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
        if (process.env.DOM_SHOTS_DIR) {
          await page.screenshot({path: `${process.env.DOM_SHOTS_DIR}/${name}-${width}-${scheme}.png`, animations: "disabled"});
        }
      };
      await page.goto("/app/system");
      const firstRole = page.locator('[aria-controls="chat-details"]');
      await expect(firstRole).toBeVisible();
      const shell = page.locator(".dashboard-new");
      const canvas = await shell.evaluate(el => getComputedStyle(el).backgroundColor);
      await expect(page.locator("#main .look-surface")).toHaveCSS("background-color", canvas);
      expect((await firstRole.boundingBox())!.y).toBeLessThan(height * 0.4);
      await expect(page.getByRole("navigation", { name: "Settings pages" })).toHaveCount(0);
      const settings = page.getByRole("navigation", { name: "Settings sections" });
      await expect(settings.getByRole("link", { name: "Setup" })).toHaveCount(0);
      await capture("settings");
      await settings.getByRole("button", { name: "All settings sections" }).click();
      await page.getByRole("menuitem", { name: "Setup" }).click();
      await expect(page.locator("#setup-required")).toBeVisible();
      await capture("setup");
      await page.route("**/api/home", async route => {
        const data = await (await route.fetch()).json();
        Object.assign(data.waiting, { count: 0, decisions: 0, automatic_sends: 0, items: [] });
        data.desktop.task = null;
        data.vibe.title = "";
        data.vibe.description = "";
        data.vibe.history = [];
        data.vibe.notice = null;
        data.presence.state = "offline";
        data.activity = "idle";
        // One quiet day like the empty queue, plus longer days where the calendar must grow independently.
        if (width === 1280) data.surfacing = [];
        else data.surfacing = data.surfacing.filter((item: {id: string}) => item.id !== "now");
        await route.fulfill({json:data});
      });
      await page.goto("/app/today");
      await expect(page.locator("#waiting-title")).toBeVisible();
      await expect(page.locator("#schedule-title")).toBeVisible();
      await expect(page.getByText("Nothing waiting", { exact: true })).toBeVisible();
      await expect(page.locator("#main .look-surface")).toHaveCSS("background-color", canvas);
      await expect(page.locator('[aria-labelledby="presence-title"]')).toBeVisible();
      if (width >= 1024) {
        const waiting = (await page.locator('[aria-labelledby="waiting-title"]').boundingBox())!;
        const presence = (await page.locator('[aria-labelledby="presence-title"]').boundingBox())!;
        expect(presence.y - waiting.y - waiting.height).toBeLessThanOrEqual(18);
      }
      await expect(page.getByText(/Google Calendar is disconnected/)).toBeVisible();
      await capture("today");
      await page.goto("/app");
      const list = page.getByRole("navigation", { name: "Chats" });
      if (width < 768) await page.getByRole("button", { name: "All chats" }).click();
      await list.getByRole("link", { name: /^Weekend crew/ }).click();
      const field = page.locator("#talk-note");
      await expect(field).toBeEnabled();
      await expect(field).not.toBeFocused();
      await expect(page.getByRole("log")).toBeVisible();
      await capture("chat");
      await field.focus();
      await expect(field).toHaveCSS("outline-style", "none");
      await expect(page.locator("[data-composer] fieldset")).toHaveCSS("outline-style", "solid");
    });
  }
}

test("chat photos follow their room and missing photos fall back to initials", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  const jpeg = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 32;
    const ctx = canvas.getContext("2d")!;
    ctx.fillStyle = "#427950";
    ctx.fillRect(0, 0, 32, 32);
    return canvas.toDataURL("image/jpeg").split(",")[1];
  });
  await page.route("**/api/chats/photo?*", async route => {
    const room = new URL(route.request().url()).searchParams.get("chat_id");
    await route.fulfill(room === "-4001" ? { contentType: "image/jpeg", body: Buffer.from(jpeg, "base64") } : { status: 204 });
  });
  await page.goto("/app");
  const rooms = page.getByRole("navigation", { name: "Chats" });
  const group = rooms.getByRole("link", { name: /^Weekend crew/ });
  const friend = rooms.getByRole("link", { name: /^DM with Alex/ });
  await expect(group.locator("img")).toHaveJSProperty("naturalWidth", 32);
  await expect(group.locator("img")).toHaveCSS("opacity", "1");
  await expect(friend.getByText("AL", { exact: true })).toBeVisible();
  await group.click();
  await expect(page.locator("[data-talk-card] img").first()).toHaveJSProperty("naturalWidth", 32);
  await friend.click();
  await expect(page.locator("[data-chat-title]")).toHaveText("DM with Alex");
  await expect(page.locator("[data-talk-card] img[src^='/api/chats/photo']")).toHaveCSS("opacity", "0");
  await expect(page.locator("#talk-note")).not.toBeFocused();
});
