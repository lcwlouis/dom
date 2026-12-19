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
