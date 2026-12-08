import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { LAYERED_PORT } from "./preview";

// Layered memory's pages (spec §9) against tests/web_preview.py --layered: the overview, a page, a fact's drawer, the
// Inbox and Dom's own life, on a phone and a desktop in both themes, each checked with axe. The writes run last, in
// their own block, since they change the preview's memory.

const BASE = `http://127.0.0.1:${LAYERED_PORT}`;
const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;

test.use({ baseURL: BASE });

async function axe(page: Page, include?: string) {
  const builder = new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]);
  const result = await (include ? builder.include(include) : builder).analyze();
  expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

async function alexPage(page: Page) {
  await page.goto("/app/memory");
  await page.getByRole("link", { name: /^Alex/ }).click();
  await expect(page.getByRole("heading", { name: "Alex", level: 2 })).toBeVisible();
}

const screens: { name: string; open: (page: Page) => Promise<void>; drawer?: boolean }[] = [
  {
    name: "memory-layered-overview",
    open: async (page) => {
      await page.goto("/app/memory");
      await expect(page.getByText("Always in mind", { exact: true })).toBeVisible();
      await expect(page.getByRole("heading", { name: "Recent changes" })).toBeVisible();
    },
  },
  { name: "memory-layered-page", open: alexPage },
  {
    name: "memory-layered-drawer",
    drawer: true,
    open: async (page) => {
      await alexPage(page);
      await page.getByRole("button", { name: /Works the night shift/ }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await expect(page.getByRole("dialog").getByText("History", { exact: true })).toBeVisible();
    },
  },
  {
    name: "memory-layered-inbox",
    open: async (page) => {
      await page.goto("/app/memory/inbox");
      await expect(page.getByRole("group", { name: /^Disputed/ })).toBeVisible();
    },
  },
  {
    name: "memory-layered-dom",
    open: async (page) => {
      await page.goto("/app/memory/dom");
      await expect(page.getByText("How Dom feels about people")).toBeVisible();
      await expect(page.getByRole("heading", { name: "His world" })).toBeVisible();
    },
  },
];

for (const scheme of ["dark", "light"] as const) {
  for (const [device, viewport] of Object.entries(viewports)) {
    test.describe(`${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme });
      for (const screen of screens) {
        test(screen.name, async ({ page }) => {
          await page.clock.setFixedTime(PREVIEW_NOW);
          await screen.open(page);
          await page.evaluate(() => document.fonts.ready);
          const target = screen.drawer ? page.getByRole("dialog") : page;
          await expect(target).toHaveScreenshot(`${screen.name}-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")] });
          await axe(page, screen.drawer ? "[role=dialog]" : undefined);
        });
      }
    });
  }
}

test.describe("layered memory", () => {
  test.use({ viewport: viewports.desktop, colorScheme: "dark" });

  test("World's old address opens Dom's own life, and the old Memory files stay one click away", async ({ page }) => {
    await page.goto("/app/memory/world");
    await expect(page).toHaveURL(/\/app\/memory\/dom$/);
    await expect(page.getByRole("link", { name: "Talk to Dom about his world" })).toHaveAttribute("href", "/app/memory?talk=world&from=world");
    await page.goto("/app/memory");
    await page.getByRole("link", { name: "Soul file and imports" }).click();
    await expect(page).toHaveURL(/files=1/);
    await expect(page.getByRole("heading", { name: "Memory", level: 1 })).toBeVisible();
  });

  test("the tabs: Inbox with its count, Dom's life, and no World", async ({ page }) => {
    await page.goto("/app/memory");
    const tabs = page.getByRole("navigation", { name: /Memory|Library/ });
    await expect(page.getByRole("link", { name: /^Inbox/ }).first()).toBeVisible();
    await expect(page.getByRole("link", { name: "Dom's life" }).first()).toBeVisible();
    await expect(tabs.getByRole("link", { name: "World" })).toHaveCount(0);
  });

  test("a correction in the drawer shows in Recent changes and Undo puts it back", async ({ page }) => {
    await alexPage(page);
    await page.getByRole("button", { name: /Works the night shift/ }).click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("textbox", { name: /^The fact, on Alex/ }).fill("Works the late shift at the station");
    await drawer.getByRole("button", { name: "Save wording" }).click();
    await expect(page.getByText("Works the late shift at the station").first()).toBeVisible();
    await page.keyboard.press("Escape");
    await page.goto("/app/memory");
    const change = page.getByRole("region", { name: "Recent changes" }).getByRole("listitem").filter({ hasText: "Works the late shift" }).first();
    await change.getByRole("button", { name: /^Undo/ }).click();
    await alexPage(page);
    await expect(page.getByRole("button", { name: /Works the night shift/ })).toBeVisible();
  });

  test("an Inbox card is answered in place", async ({ page }) => {
    await page.goto("/app/memory/inbox");
    const card = page.getByRole("group", { name: /^Move out of mind/ });
    await card.getByRole("button", { name: "Keep in mind" }).click();
    await expect(card).toHaveCount(0);
  });

  test("Forget asks first, then the fact is gone", async ({ page }) => {
    await alexPage(page);
    await page.getByRole("button", { name: /Has a grey cat/ }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Forget…" }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText("can't be undone");
    await confirm.getByRole("button", { name: "Forget", exact: true }).click();
    await expect(page.getByRole("button", { name: /Has a grey cat/ })).toHaveCount(0);
  });

  test("Dom's own life: Copy to my page files a journal line on yours", async ({ page }) => {
    await page.goto("/app/memory/dom");
    await page.getByRole("button", { name: "Copy to my page" }).first().click();
    await expect(page.getByText("Copied to your page.")).toBeVisible();
  });
});
