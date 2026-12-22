import { expect, test, type Page } from "@playwright/test";

// The dashboard's search finds a private draft by its title and opens it in the Library's reader. The preview's own
// draft, "Station picnic", has two versions: version 1 says "Café at noon.", the current one "Museum at two.".

const shelf = (page: Page) => page.getByRole("region", { name: /^Artifacts/ });
const hit = (page: Page) => shelf(page).getByRole("link", { name: /Station picnic/ });

for (const look of ["new", "classic"] as const) {
  for (const width of [1280, 375]) {
    test(`search opens the current draft and Back returns to the results (${look}, ${width})`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      await page.addInitScript((value) => localStorage.setItem("dom-look", value), look);
      await page.goto("/app/work/briefs");
      if (width === 1280) {
        await page.locator("#global-search").fill("picnic STATION");
        await page.locator("#global-search").press("Enter");
      } else {
        await page.goto("/app/search");
        await page.locator("#search-page-query").fill("picnic STATION");
        await page.locator("#search-page-query").press("Enter");
      }
      await expect(hit(page)).toHaveCount(1);
      await expect(hit(page)).toContainText("Markdown document");
      await expect(shelf(page)).not.toContainText(/Museum|Café/);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);

      await hit(page).click();
      await expect(page).toHaveURL(/\/app\/work\/artifacts\?id=[a-f0-9]{32}$/);
      await expect(page.getByText("Museum at two.")).toBeVisible();
      await expect(page.getByRole("link", { name: "Download v2" })).toBeVisible();

      await page.goBack();
      await expect(page).toHaveURL(/\/app\/search\?q=picnic%20STATION$/);
      await expect(hit(page)).toBeVisible();
    });
  }
}

test("words from a draft's text find no draft", async ({ page }) => {
  await page.goto("/app/search?q=museum");
  await expect(page.getByText("“museum”.")).toBeVisible();
  await expect(shelf(page)).toHaveCount(0);
});

test("a result for a draft deleted since says so and shows none of it", async ({ page }) => {
  await page.goto("/app/search?q=picnic");
  await expect(hit(page)).toBeVisible();
  // The preview serves every screen test, so the deletion is played here: the server answers an old link like this.
  await page.route(/\/api\/artifacts\/[a-f0-9]{32}/, (route) => route.fulfill({ status: 404, json: { detail: "Artifact or version not found." } }));
  await hit(page).click();
  await expect(page.getByText("Artifact unavailable")).toBeVisible();
  await expect(page.getByText("Museum at two.")).toHaveCount(0);
});
