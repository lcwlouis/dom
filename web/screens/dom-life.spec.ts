import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { LAYERED_PORT } from "./preview";

test.use({ baseURL: `http://127.0.0.1:${LAYERED_PORT}` });
test.beforeEach(async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
});

for (const width of [375, 390, 768, 1280]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Dom's life at ${width} in ${colorScheme}`, async ({page}) => {
      await page.setViewportSize({width, height: width === 375 ? 568 : width === 390 ? 600 : 820});
      await page.emulateMedia({colorScheme, reducedMotion: "reduce"});
      const capture = async (view: string) => {
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
        if (process.env.DOM_SHOTS_DIR) {
          await page.screenshot({path: `${process.env.DOM_SHOTS_DIR}/${view}-${width}-${colorScheme}.png`, fullPage:true});
        }
        if (width === 375 || width === 1280) {
          const result = await new AxeBuilder({page}).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
          expect(result.violations.map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
        }
      };

      await page.goto("/app/memory/dom");
      const latest = page.locator("main article");
      await expect(latest.getByText("bright", {exact:false})).toBeVisible();
      await expect(latest.locator("p")).toHaveText(/^A slow Sunday/);
      await expect(latest.locator("p")).toBeInViewport();
      await capture("journal");
      const older = page.locator("main details").first();
      await older.locator("summary").press("Enter");
      await expect(older.locator("p")).toContainText("Alex finally booked the train");

      await page.getByRole("button", {name:"Life sheet and places"}).click();
      await expect(page.locator("#dom-world")).toBeFocused();
      await expect(page.getByRole("button", {name:"Edit sheet"})).toBeInViewport();
      const places = page.getByRole("list", {name:"Places"});
      await expect(places.getByRole("img")).toBeVisible();
      await capture("world");
      const jump = page.getByRole("button", {name:"Places", exact:true});
      if (width < 768) {
        await expect(jump).toBeInViewport();
        await jump.click();
      } else {
        await expect(jump).toHaveCount(0);
      }
      await expect(places).toBeInViewport();
      expect((await places.locator("h3").first().boundingBox())!.width).toBeGreaterThan(160);
      await page.getByRole("button", {name:"Back to journal"}).click();
      await expect(page.locator("#dom-journal")).toBeFocused();
      await expect(older.locator("p")).toBeVisible();
    });
  }
}

test("the old World link opens the life sheet, keeps the query and returns to the journal", async ({page}) => {
  await page.goto("/app/memory/world?proposal=demo");
  await expect(page.getByRole("link", {name:"Talk to Dom about his world"})).toHaveAttribute("href", "/app/memory?talk=world&from=world");
  await page.getByRole("button", {name:"Back to journal"}).click();
  await expect(page).toHaveURL(/dom\?proposal=demo$/);
});

test("switching views keeps drafts, leaving the Library asks once", async ({page}) => {
  await page.goto("/app/memory/dom");
  await page.getByRole("button", {name: "Write a fact"}).click();
  await page.locator("#copy-text").fill("I collect postcards.");
  await page.getByRole("button", {name: "Life sheet and places"}).click();
  await page.getByRole("button", {name: "Edit sheet"}).click();
  await expect(page.locator("#world-sheet")).toBeFocused();
  await page.locator("#world-sheet").fill("A walk at noon");
  await page.getByRole("button", {name: "Add place"}).click();
  await expect(page.locator("#new-place-name")).toBeFocused();
  await page.locator("#new-place-name").fill("The park");
  await page.getByRole("button", {name:"Back to journal"}).click();
  await expect(page.locator("#copy-text")).toHaveValue("I collect postcards.");
  let prompts = 0;
  page.on("dialog", async dialog => { prompts++; await dialog.dismiss(); });
  await page.getByRole("navigation", {name:"Library sections"}).getByRole("link", {name:"Memory"}).click();
  expect(prompts).toBe(1);
  await page.getByRole("button", {name: "Life sheet and places"}).click();
  await expect(page.locator("#world-sheet")).toHaveValue("A walk at noon");
  await expect(page.locator("#new-place-name")).toHaveValue("The park");
});

test("a long history stays searchable without burying interests", async ({page}) => {
  await page.setViewportSize({width:375, height:568});
  await page.route("**/layered/dom", route => route.fulfill({json:{
    journal: [{date:"2026-11-22", mood:"calm", entry:"An early walk."}],
    interests:["## Outdoors", "- Tide pools"],
    reflections: Array.from({length:200}, (_, i) => ({
      id:200-i, page_label:i === 199 ? "River" : "Jo", journal_date:"2026-11-20",
      text:i === 199 ? "Enjoyed our quiet walk." : "Thought about the rain."
    }))
  }}));
  await page.goto("/app/memory/dom");
  const results = page.getByRole("button",{name:"Remove this feeling"});
  await expect(results).toHaveCount(3);
  await page.getByRole("button",{name:"Show more"}).click();
  await expect(results).toHaveCount(8);
  const filter = page.getByRole("searchbox",{name:"Search feelings"});
  await filter.fill("river");
  await expect(results).toHaveCount(1);
  await expect(page.getByText("Enjoyed our quiet walk.")).toBeVisible();
  await filter.fill("no match");
  await expect(page.getByText("No matching feelings.")).toBeVisible();
  await filter.clear();
  await expect(results).toHaveCount(3);
  await expect(page.getByRole("button", {name:"Remove Tide pools"})).toBeVisible();
});
