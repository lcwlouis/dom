import { test } from "./classic";
import { expect } from "@playwright/test";

test("long Between chats status wraps on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/between-chats", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.items[0].state_label = "Would not have sent it";
    data.items[0].drop_reason = "too many alerts already today " + "unbreakable".repeat(8);
    await route.fulfill({ response, json: data });
  });
  await page.goto("/app/today/between");
  await expect(page.getByText(/too many alerts already today/).first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
});

test("Activities shows no pause or resume action while off", async ({ page }) => {
  await page.route("**/api/memory/activities", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.settings.mode = "off";
    data.state.paused = true;
    await route.fulfill({ response, json: data });
  });
  await page.goto("/app/memory/activities");
  await expect(page.getByText("Activity sharing is off", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: /^(Pause|Resume) sharing$/ })).toHaveCount(0);
});
