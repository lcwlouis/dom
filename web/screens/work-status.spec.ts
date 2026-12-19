import { expect, test } from "@playwright/test";

test("Today and Inspect use the same wording for a task needing the owner", async ({ page }) => {
  await page.setViewportSize({width: 390, height: 720});
  await page.goto("/app/today");
  const card = page.getByRole("link", {name: /Active task/});
  await expect(card).toContainText("Waiting for you");
  await card.click();
  await expect(page.getByRole("button", {name: "I'm done, resume Dom"})).toBeVisible();
});

for (const look of ["new", "classic"]) {
  for (const enabled of [false, true]) {
    test(`${look} distinguishes saved schedules from active jobs when scheduling is ${enabled ? "on" : "off"}`, async ({page}) => {
      await page.setViewportSize({width: 390, height: 720});
      await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
      await page.route("**/api/work/jobs", async route => {
        const response = await route.fetch();
        const data = await response.json();
        data.enabled = enabled;
        data.setup.jev = true;
        data.jobs[0].status = "active";
        data.jobs[0].next_run = "Tomorrow 07:15";
        data.jobs[1].status = "paused";
        data.jobs[1].next_run = null;
        await route.fulfill({json: data});
      });
      await page.goto("/app/work/jobs");
      const list = page.getByRole("list", {name: "Scheduled jobs"});
      await expect(list).toBeVisible();
      await expect(list.getByText(/^paused$/i).first()).toBeVisible();
      await expect(list.getByText(/^active$/i).first()).toBeVisible({visible: enabled});
      await expect(list.getByText(/Tomorrow 07:15/).first()).toBeVisible({visible: enabled});
      if (!enabled) {
        await expect(list.getByText(/^saved$/i).first()).toBeVisible();
        if (look === "new") {
          await list.getByRole("button").first().click();
          const panel = page.getByRole("dialog");
          await expect(panel).toContainText("Scheduled jobs are off");
          await expect(panel).not.toContainText("Tomorrow 07:15");
        }
      }
    });
  }
}

for (const width of [320, 390]) {
  test(`the DM time and handoff help stay readable at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 640 });
    await page.clock.setFixedTime(new Date("2026-11-22T20:30:00Z"));
    await page.goto("/app");
    const subtitle = page.locator("[data-chat-title] + p");
    await expect(subtitle).toContainText(/Your DM · .*till \d+:\d+/);
    const fits = await subtitle.evaluate(el => el.scrollWidth <= el.clientWidth + 1);
    expect.soft(fits).toBe(true);

    await page.goto("/app/work");
    const row = page.locator("[data-active-build-row]");
    const help = row.getByRole("button", { name: "About handoffs" });
    await expect(help).toBeVisible();
    const offset = await help.evaluate(el => el.getBoundingClientRect().top - el.closest("p")!.getBoundingClientRect().top);
    expect.soft(offset).toBeLessThan(5);
    await help.click();
    await expect(page.getByText("Logins you make here are kept for later tasks.").first()).toBeVisible();
    await expect(row.getByRole("button", { name: "Inspect", exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}
