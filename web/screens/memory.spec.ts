import AxeBuilder from "@axe-core/playwright";
import { test } from "./classic";
import { expect, type Page } from "@playwright/test";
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

  test("the tabs: Inbox with its count, Dom's life, and no World or Review", async ({ page }) => {
    await page.goto("/app/memory");
    const tabs = page.getByRole("navigation", { name: /Memory|Library/ });
    await expect(page.getByRole("link", { name: /^Inbox/ }).first()).toBeVisible();
    await expect(page.getByRole("link", { name: "Dom's life" }).first()).toBeVisible();
    await expect(tabs.getByRole("link", { name: "World" })).toHaveCount(0);
    await expect(tabs.getByRole("link", { name: /^Review/ })).toHaveCount(0);
  });

  test("Review's old address opens the Inbox, whose pills filter its cards and the edits waiting for you", async ({ page }) => {
    await page.goto("/app/memory/review");
    await expect(page).toHaveURL(/\/app\/memory\/inbox$/);
    const show = page.getByRole("group", { name: "Show" });
    await expect(show.getByRole("button", { name: /^Everything/ })).toHaveAttribute("aria-pressed", "true");
    const disputed = page.getByRole("group", { name: /^Disputed/ });
    const edit = page.getByText("Check weekend times too.").first();
    await expect(disputed).toBeVisible();
    await expect(edit).toBeVisible();
    await show.getByRole("button", { name: /^Memory edits/ }).click();
    await expect(disputed).toHaveCount(0);
    await expect(edit).toBeVisible();
    await show.getByRole("button", { name: /^Disputed/ }).click();
    await expect(disputed).toBeVisible();
    await expect(page.getByText("Check weekend times too.")).toHaveCount(0);
  });

  const partialForget = {
    unit: 1, failed_files: ["private/USER.md"],
    message: "Removed from memory. Could not clean up private/USER.md.",
  };

  test("Forget from a fact drawer reports incomplete note cleanup", async ({ page }) => {
    await page.route("**/api/memory/layered/forget", (route) => route.fulfill({ json: partialForget }));
    await alexPage(page);
    await page.getByRole("button", { name: /Has a grey cat/ }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Forget…" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Forget", exact: true }).click();
    await expect(page.getByText(partialForget.message, { exact: true })).toBeVisible();
  });

  test("a request to forget is one card, forgotten or kept in place", async ({ page }) => {
    const card = { id: 91, kind: "forget_ask", kind_label: "Asked to forget", state: "needs_owner", text: "Has a grey cat called Pixel",
      reason: "Alex asked Dom to forget this. It didn't come only from them, so it's your call.", created_at: "2026-11-21T09:00:00+00:00",
      fact: null, page_id: null, page_label: null };
    let sent: unknown = null;
    await page.route("**/api/memory/layered/inbox", async (route) => {
      if (route.request().method() === "POST") {
        sent = route.request().postDataJSON();
        return route.fulfill({ json: partialForget });
      }
      return route.fulfill({ json: { pages: [], items: sent ? [] : [card] } });
    });
    await page.goto("/app/memory/inbox");
    const forget = page.getByRole("group", { name: /^Asked to forget/ });
    await expect(forget.getByRole("button", { name: "Keep it" })).toBeVisible();
    await expect(page.getByRole("button", { name: /^Asked to forget\s*1$/ })).toBeVisible();
    await forget.getByRole("button", { name: "Forget for good" }).click();
    await expect(forget).toHaveCount(0);
    await expect(page.getByText(partialForget.message, { exact: true })).toBeVisible();
    expect(sent).toMatchObject({ id: 91, action: "forget" });
  });

  test("the search box finds a page and a fact, and a fact's hit opens its drawer", async ({ page }) => {
    await page.goto("/app/search?q=grey%20cat");
    await page.getByRole("main").getByRole("link", { name: /Has a grey cat called Pixel/ }).click();
    await expect(page).toHaveURL(/\/app\/memory\?page=\d+&fact=\d+$/);
    await expect(page.getByRole("dialog").getByRole("textbox", { name: /^The fact, on Alex/ })).toHaveValue("Has a grey cat called Pixel");
    await page.goto("/app/search?q=weekend%20crew");
    await expect(page.getByRole("main").getByRole("link", { name: /^Weekend crew\s*A page in Dom's memory/ })).toBeVisible();
  });

  test("the drawer's Who can see it shows a group fact's group, not a blank", async ({ page }) => {
    await page.goto("/app/memory");
    await page.getByRole("link", { name: /^Weekend crew/ }).click();
    await page.getByRole("button", { name: /Plans a trip to the coast/ }).first().click();
    const audience = page.getByRole("dialog").getByRole("combobox", { name: "Who can see it" });
    await expect(audience.locator("option:checked")).toHaveText(/^Weekend crew/);
  });

  test("Always in mind shows a few until asked, so Pages stay near the top", async ({ page }) => {
    await page.goto("/app/memory");
    const show = page.getByRole("button", { name: /^Show all \d+$/ });
    await expect(show).toBeVisible();
    const card = page.locator("[data-slot=card]").filter({ hasText: "Always in mind" }).first();
    await expect(card.getByRole("listitem")).toHaveCount(5);
    await show.click();
    await expect(page.getByRole("button", { name: "Show fewer" })).toHaveAttribute("aria-expanded", "true");
  });

  test("the overview's explanations sit behind (i), and your own facts' default line goes unsaid", async ({ page }) => {
    await page.goto("/app/memory");
    const card = page.locator("[data-slot=card]").filter({ hasText: "Always in mind" }).first();
    await expect(page.getByText("Read on every turn", { exact: false })).toBeHidden();
    await page.getByRole("button", { name: "About Always in mind" }).click();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Read on every turn" })).toBeVisible();
    await page.keyboard.press("Escape");
    for (const name of ["About Pages", "About Recent changes"]) await expect(page.getByRole("button", { name })).toBeVisible();
    // "You · Only your DM" is every fact of yours: the row says nothing more. Another page's fact still names it.
    await expect(card.getByRole("button", { name: "Likes long walks" })).toHaveText("Likes long walks");
    await expect(card.getByRole("button", { name: /^Allergic to peanuts/ })).toContainText("Alex");
    await page.goto("/app/memory/dom");
    await expect(page.getByText("Dom's own diary.", { exact: false })).toBeHidden();
    await expect(page.getByRole("button", { name: "About his journal" })).toBeVisible();
  });

  test("Pages fold empty and unnamed pages, and each kind's long list", async ({ page }) => {
    const people = ["Ana", "Ben", "Cy", "Dee", "Eli", "Fay", "Gus"].map((label, i) => ({
      id: 900 + i, kind: "person", label, default_visibility: "source_chat", facts: 2, always_in_mind: 0,
    }));
    await page.route("**/api/memory/layered", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.pages.push(...people, { id: 990, kind: "person", label: "Unnamed person 990", default_visibility: "source_chat", facts: 3, always_in_mind: 0 });
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/memory");
    const pages = page.getByRole("region", { name: "Pages" }).or(page.locator("section[aria-labelledby=memory-pages]"));
    const peopleCard = pages.locator("[data-slot=card]").filter({ hasText: "People" });
    await expect(peopleCard.getByRole("link")).toHaveCount(5);
    await expect(pages.getByRole("link", { name: /^Unnamed person/ })).toHaveCount(0);
    const more = peopleCard.getByRole("button", { name: /^\d+ more$/ });
    await more.click();
    await expect(peopleCard.getByRole("button", { name: "Show fewer" })).toHaveAttribute("aria-expanded", "true");
    await expect(peopleCard.getByRole("link", { name: /^Gus/ })).toBeVisible();
    await pages.getByRole("button", { name: /^Show \d+ empty or unnamed pages?$/ }).click();
    await expect(pages.getByRole("link", { name: /^Unnamed person 990/ })).toBeVisible();
    // A filter finds a folded page by its name.
    await page.getByRole("button", { name: "Hide empty and unnamed pages" }).click();
    await page.getByLabel("Filter pages by name").fill("unnamed");
    await expect(pages.getByRole("link", { name: /^Unnamed person 990/ })).toBeVisible();
  });

  test("Always in mind is one line, with the tokens on tap", async ({ page }) => {
    await page.goto("/app/memory");
    const card = page.locator("[data-slot=card]").filter({ hasText: "Always in mind" }).first();
    await expect(card.getByText(/^Dom keeps \d+ things? in mind/)).toBeVisible();
    await expect(card.getByRole("meter")).toHaveCount(0);
    const details = card.getByText(/of 2,000 tokens/);
    await expect(details).toBeHidden();
    await card.locator("summary").click();
    await expect(details).toBeVisible();
    await expect(details).toContainText("keeps it near 1,300");
  });

  test("a card Dom couldn't place picks no page for you", async ({ page }) => {
    await page.goto("/app/memory/inbox");
    const card = page.getByRole("group", { name: /^Not filed: Is learning the accordion/ });
    await expect(card.getByRole("button", { name: "File it" })).toBeDisabled();
    await card.getByRole("combobox", { name: "File on" }).selectOption({ label: "Alex" });
    await expect(card.getByRole("button", { name: "File it" })).toBeEnabled();
  });

  test("an overnight move says whose page it was on, with Keep in mind beside it", async ({ page }) => {
    await page.goto("/app/memory");
    const night = page.getByRole("region", { name: "Recent changes" }).getByRole("listitem")
      .filter({ hasText: "Overnight: kept Always in mind short" }).first();
    await night.locator("summary").click();
    const move = night.getByRole("listitem").filter({ hasText: "Has a grey cat called Pixel" });
    await expect(move).toContainText("Alex's page · Not mentioned in six weeks");
    await expect(move.getByRole("button", { name: "Keep in mind" })).toBeVisible();
  });

  test("undoing a change of several facts asks first, and Keep them changes nothing", async ({ page }) => {
    await page.goto("/app/memory");
    const recent = page.getByRole("region", { name: "Recent changes" });
    const several = recent.getByRole("listitem").filter({ hasText: /Added by you[\s\S]*\b([2-9]|\d\d+) changes/ }).first();
    await several.getByRole("button", { name: /^Undo/ }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText(/Undo all \d+ changes\?/);
    await confirm.getByRole("button", { name: "Keep them" }).click();
    await expect(several.getByRole("button", { name: /^Undo/ })).toBeVisible();
  });

  test("a correction in the drawer shows in Recent changes and Undo puts it back", async ({ page }) => {
    await alexPage(page);
    await page.getByRole("button", { name: /Works the night shift/ }).click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("textbox", { name: /^The fact, on Alex/ }).fill("Works the late shift at the station");
    const preview = drawer.getByRole("group", { name: "Unsaved correction" });
    await expect(preview).toContainText("Works the night shift");
    await expect(preview).toContainText("Works the late shift at the station");
    await expect(preview).toContainText("Same audience · Only your DM");
    await drawer.getByRole("button", { name: "Save wording" }).click();
    await expect(preview).toHaveCount(0);
    await expect(drawer.getByText("Current wording", { exact: false }).first()).toBeVisible();
    await expect(page.getByText("Works the late shift at the station").first()).toBeVisible();
    await page.keyboard.press("Escape");
    await page.goto("/app/memory");
    const change = page.getByRole("region", { name: "Recent changes" }).getByRole("listitem").filter({ hasText: "Works the late shift" }).first();
    await change.getByRole("button", { name: /^Undo/ }).click();
    // This fact also had an open dispute. The correction retired it, and undo restores both.
    const confirm = page.getByRole("alertdialog", { name: "Undo all 2 changes?" });
    await expect(confirm).toContainText("After undo: Only your DM");
    await confirm.getByRole("button", { name: "Undo all 2" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Undone." })).toBeVisible();
    await alexPage(page);
    await expect(page.getByRole("button", { name: /Works the night shift/ })).toBeVisible();
    await page.goto("/app/memory/inbox");
    await expect(page.getByText("Works the day shift at the station now", { exact: true }).first()).toBeVisible();
  });

  test("Add a fact puts your own words on the page", async ({ page }) => {
    await alexPage(page);
    await page.getByRole("button", { name: "Add a fact" }).click();
    const box = page.getByRole("textbox", { name: "A fact about Alex" });
    await expect(box).toBeFocused();
    await box.fill("Is learning Portuguese");
    await page.getByRole("button", { name: "Add it" }).click();
    await expect(page.getByText("Added.")).toBeVisible();
    await expect(page.getByRole("button", { name: /Is learning Portuguese/ })).toBeVisible();
  });

  test("a near-twin page suggests a merge, and merging keeps every fact", async ({ page }) => {
    await page.goto("/app/memory");
    await page.getByRole("link", { name: /^Boulder Barn/ }).click();
    const note = page.getByRole("note").filter({ hasText: "Looks like the same thing as The boulder barn" });
    await expect(note).toBeVisible();
    await note.getByRole("button", { name: "Merge with The boulder barn…" }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm.getByRole("combobox", { name: "Page to merge in" }).locator("option:checked")).toHaveText(/^The boulder barn/);
    await confirm.getByRole("button", { name: "Merge The boulder barn" }).click();
    await expect(page.getByRole("button", { name: /Closes early on Mondays/ })).toBeVisible();
    await expect(page.getByRole("button", { name: /Runs a bouldering league/ })).toBeVisible();
    await expect(note).toHaveCount(0);
    await page.goto("/app/memory");
    await expect(page.getByRole("link", { name: /^The boulder barn/ })).toHaveCount(0);
    const merged = page.getByRole("region", { name: "Recent changes" }).getByRole("listitem")
      .filter({ hasText: "Merged The boulder barn into Boulder Barn" }).first();
    await expect(merged.getByRole("button", { name: /^Undo/ })).toBeVisible();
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

  test("Dom's own life: Copy to my page opens the line to reword, and files your words", async ({ page }) => {
    await page.goto("/app/memory/dom");
    const copy = page.getByRole("button", { name: /^Copy to my page/ }).first();
    await copy.click();
    const box = page.getByRole("textbox", { name: "As a fact on your page (reword it so it is about you)" });
    await expect(box).toBeFocused();
    const line = await box.inputValue();
    expect(line).not.toBe("");
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(box).toHaveCount(0); // nothing filed: Cancel closes it
    await copy.click();
    await box.fill("Wants to see the tide tables");
    await page.getByRole("button", { name: "Save to my page" }).click();
    await expect(page.getByText("Saved to your page.")).toBeVisible();
    await page.goto("/app/memory");
    await page.getByRole("link", { name: /^You\b/ }).first().click();
    await expect(page.getByText("Wants to see the tide tables")).toBeVisible();
    await expect(page.getByText(line, { exact: true })).toHaveCount(0); // never Dom's line word for word
  });
});
