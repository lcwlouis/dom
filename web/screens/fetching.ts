import { test as base } from "@playwright/test";

export { expect } from "@playwright/test";

/** `test` for screens whose routes read the preview's own answer (`route.fetch`). The app polls, so a test can end while such a
 * route is still waiting for that answer, and Playwright then fails a test that passed ("route.fetch: Test ended"). Here the
 * page waits for those routes to finish first, so an error of theirs still shows. */
export const test = base.extend({
  page: async ({ page }, use) => {
    await use(page);
    await page.unrouteAll({ behavior: "wait" });
  },
});
