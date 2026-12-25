import { test as base } from "./fetching";

// Keep exercising the original dashboard and its existing visual baselines after the default changed.
export const test = base.extend({
  page: async ({ page }, use) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));
    await use(page);
  },
});
