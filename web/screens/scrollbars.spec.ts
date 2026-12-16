import { expect, test } from "@playwright/test";

// Chromium normally disables its scrollbars in headless runs.
test.use({ launchOptions: {ignoreDefaultArgs: ["--hide-scrollbars"]}, viewport: {width:1280, height:760} });

for (const theme of ["light", "dark"] as const) {
  test(`New look native scrollbars keep a stable gutter in ${theme}`, async ({page}) => {
    await page.emulateMedia({colorScheme:theme, reducedMotion:"reduce"});
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
    await page.goto("/app/system");
    await expect(page.locator('[aria-controls="chat-details"]')).toBeVisible();
    const geometry = () => page.evaluate(() => {
      const root = document.documentElement;
      const thumb = getComputedStyle(root, "::-webkit-scrollbar-thumb");
      return {
        width: window.innerWidth - root.clientWidth,
        border: thumb.borderLeftWidth,
        fill: thumb.backgroundColor,
        track: getComputedStyle(root, "::-webkit-scrollbar-track").backgroundColor,
      };
    });
    const canvas = await page.locator(".dashboard-new").evaluate(el => getComputedStyle(el).backgroundColor);
    await expect(page.locator("html")).toHaveCSS("background-color", canvas);
    const normal = await geometry();
    expect(normal).toEqual({
      width: 16, border: "5px", fill: theme === "light" ? "rgb(110, 135, 123)" : "rgb(121, 162, 142)",
      track: "rgba(0, 0, 0, 0)",
    });
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/" + theme + ".png"});
    await page.mouse.move(1272, 48);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    expect((await geometry()).width).toBe(normal.width);
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/" + theme + "-hover.png"});
    await page.mouse.down();
    await page.mouse.move(1272, 168, {steps:6});
    await page.mouse.up();
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);

    await page.goto("/app");
    const messages = page.getByRole("log");
    await expect(messages).toBeVisible();
    await expect.poll(() => messages.evaluate(el => getComputedStyle(el, "::-webkit-scrollbar-thumb").backgroundColor)).toBe(normal.fill);
    await page.emulateMedia({forcedColors:"active"});
    await expect.poll(() => page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--scroll-thumb"))).toBe("");
  });
}

test.describe("touch", () => {
  test.use({hasTouch:true});
  test("touch scrolling and hidden breadcrumb scrollbars stay native", async ({page}) => {
    await page.setViewportSize({width:375,height:568});
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
    await page.goto("/app/work/files");
    const folder = page.getByRole("navigation", {name:"Folder",exact:true});
    await expect(folder).toBeVisible();
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--scroll-thumb"))).toBe("");
    await expect(folder).toHaveCSS("scrollbar-width","none");
  });
});
