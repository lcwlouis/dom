import { expect, test, type Page } from "@playwright/test";

const label = "Waiting for the desktop's services";

/** The preview's desk with its computer at `now`, which a test changes as the start goes on. */
async function desk(page: Page, now: { status: string; startup: object | null }) {
  const data = await (await page.request.get("/api/work/desk")).json();
  const answer = () => ({ ...data, task: null, error: null, on_this_machine: true, ...now });
  await page.route(/\/api\/work\/desk(\?.*)?$/, route => route.fulfill({ json: answer() }));
  return answer;
}

for (const look of ["new", "classic"]) {
  for (const width of [320, 1280]) {
    test(`${look} look at ${width}px shows a start's stage and seconds while its request is open`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
      await page.clock.install();
      const now: { status: string; startup: object | null } = { status: "stopped", startup: null };
      const answer = await desk(page, now);
      let finish!: () => void;
      const ready = new Promise<void>(resolve => { finish = resolve; });
      await page.route("**/api/work/desk/computer", async route => {
        now.status = "starting";
        now.startup = { stage: "image", label: "Checking the desktop image", elapsed_seconds: 0 };
        await ready;
        now.status = "ready";
        now.startup = null;
        await route.fulfill({ json: { ok: true, message: "Computer ready.", ...answer() } });
      });
      await page.goto("/app/work");
      const card = page.locator("[aria-labelledby=desk-computer]");
      await card.getByRole("button", { name: "Start computer" }).click();
      await page.clock.runFor(1000);
      await expect(card.getByRole("status")).toHaveText("Checking the desktop image");
      await expect(card.getByRole("button", { name: "Start computer" })).toHaveCount(0);

      now.startup = { stage: "services", label, elapsed_seconds: 58 };
      await page.clock.runFor(4000);
      await expect(card.getByRole("status")).toHaveText(label);
      // Counted on between two answers.
      await page.clock.runFor(3000);
      await expect(card.getByText(/^1 min [0-3] s so far$/)).toBeVisible();
      await expect(card).not.toContainText("%");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);

      finish();
      await expect(card.getByRole("heading")).toHaveText(/ready$/);
      await expect(card.getByText(label)).toHaveCount(0);
    });
  }

  test(`${look} look stops counting when Dom stops answering, and shows a remote start without stages`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
    await page.clock.install();
    const now: { status: string; startup: object | null } = { status: "starting", startup: { stage: "services", label, elapsed_seconds: 20 } };
    await desk(page, now);
    await page.goto("/app/work");
    const card = page.locator("[aria-labelledby=desk-computer]");
    await expect(card.getByText(/^2\d s so far$/)).toBeVisible();
    await page.unroute(/\/api\/work\/desk(\?.*)?$/);
    await page.route(/\/api\/work\/desk(\?.*)?$/, route => route.abort());
    await page.clock.runFor(5000);
    await expect(page.getByText(/Couldn't refresh:/)).toBeVisible();
    const held = await card.getByText(/so far$/).textContent();
    await page.clock.runFor(3000);
    await expect(card.getByText(/so far$/)).toHaveText(held!);

    now.startup = null;
    await page.unroute(/\/api\/work\/desk(\?.*)?$/);
    await desk(page, now);
    await page.clock.runFor(5000);
    await expect(card.getByText(/so far$/)).toHaveCount(0);
    await expect(card.getByRole("heading")).toHaveText(/starting$/);
  });
}
