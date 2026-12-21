import { expect, test } from "@playwright/test";

// Chromium normally disables its scrollbars in headless runs.
test.use({ launchOptions: {ignoreDefaultArgs: ["--hide-scrollbars"]}, viewport: {width:1280, height:760} });

for (const theme of ["light", "dark"] as const) {
  test(`New look native scrollbars keep a stable gutter in ${theme}`, async ({page}) => {
    await page.emulateMedia({colorScheme:theme, reducedMotion:"reduce"});
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
    await page.goto("/app/system");
    await expect(page.locator('[aria-controls="chat-details"]')).toBeVisible();
    // Chromium can report a different pseudo-element state from the one it paints.
    // Sample the native gutter through the middle of the thumb, away from its rounded ends.
    const gutter = () => page.evaluate(() => innerWidth - document.documentElement.clientWidth);
    const paintedRow = async () => {
      const png = await page.screenshot({clip: {x: 1264, y: 48, width: 16, height: 1}});
      return page.evaluate(async data => {
        const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
        const bitmap = await createImageBitmap(new Blob([bytes], {type: "image/png"}));
        const ctx = new OffscreenCanvas(16, 1).getContext("2d")!;
        ctx.drawImage(bitmap, 0, 0);
        bitmap.close();
        const pixels = ctx.getImageData(0, 0, 16, 1).data;
        return Array.from({length: 16}, (_, i) => `rgb(${pixels.slice(i * 4, i * 4 + 3).join(", ")})`);
      }, png.toString("base64"));
    };
    const canvas = await page.locator(".dashboard-new").evaluate(el => getComputedStyle(el).backgroundColor);
    if (theme === "dark") expect(canvas).toBe("rgb(21, 23, 25)");
    await expect(page.locator("html")).toHaveCSS("background-color", canvas);
    const normal = theme === "light" ? "rgb(110, 135, 123)" : "rgb(121, 162, 142)";
    const active = theme === "light" ? "rgb(36, 96, 74)" : "rgb(157, 217, 184)";
    const row = (border: number, fill: string) =>
      Array.from({length: 16}, (_, i) => i < border || i >= 16 - border ? canvas : fill);
    await page.mouse.move(640, 48);
    expect(await gutter()).toBe(16);
    expect(await paintedRow()).toEqual(row(5, normal));
    const track = await page.evaluate(() => getComputedStyle(document.documentElement, "::-webkit-scrollbar-track").backgroundColor);
    expect(track).toBe("rgba(0, 0, 0, 0)");
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/" + theme + ".png"});
    await page.mouse.move(1272, 48);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    expect(await gutter()).toBe(16);
    expect(await paintedRow()).toEqual(row(3, active));
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/" + theme + "-hover.png"});
    await page.mouse.down();
    await page.mouse.move(1272, 168, {steps:6});
    await page.mouse.up();
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);

    await page.mouse.move(640, 48);
    await page.goto("/app");
    const messages = page.getByRole("log");
    await expect(messages).toBeVisible();
    await expect.poll(() => messages.evaluate(el => getComputedStyle(el, "::-webkit-scrollbar-thumb").backgroundColor)).toBe(normal);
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
