import AxeBuilder from "@axe-core/playwright";
import { mkdirSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";

// The redesign's kit (slice A): its gallery view at three widths in both themes, its dialogs, and proof that the
// "New look" switch leaves every page that hasn't moved exactly as it was (the same baselines as app.spec.ts).

/** tests/web_preview.py's NOW, as in app.spec.ts. */
const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const KIT = "/app/gallery?view=new-look";
const widths = { phone: 390, tablet: 768, desktop: 1280 } as const;
const schemes = ["light", "dark"] as const;
// DOM_SHOTS_DIR also saves each full gallery frame there, for a design review outside the baselines.
const SHOTS = process.env.DOM_SHOTS_DIR;
if (SHOTS) mkdirSync(SHOTS, { recursive: true });

const lookOn = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));
const noSideScroll = async (page: Page) =>
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);

async function axe(page: Page, scope: string) {
  const result = await new AxeBuilder({ page }).include(scope).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

/** Every day bar, with room for its 4 px focus ring, sits inside its card, and no strip has to scroll. */
async function barsInCards(page: Page) {
  const escaped = await page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>("[data-day-strip]")].flatMap((strip) => {
      const card = strip.closest(".border")!.getBoundingClientRect();
      const out = [...strip.querySelectorAll("button")]
        .map((bar) => ({ name: bar.getAttribute("aria-label"), box: bar.getBoundingClientRect() }))
        .filter(({ box }) => box.left - 4 < card.left || box.right + 4 > card.right || box.top - 4 < card.top || box.bottom + 4 > card.bottom)
        .map(({ name, box }) => `${name}: ${Math.round(box.left)}-${Math.round(box.right)} outside ${Math.round(card.left)}-${Math.round(card.right)}`);
      if (strip.scrollWidth > strip.clientWidth) out.push(`a strip scrolls: ${strip.scrollWidth} > ${strip.clientWidth}`);
      return out;
    }),
  );
  expect(escaped).toEqual([]);
}

/** The shelves whose shown label runs to more than one line or past its tile. Lines are counted from a Range over the
 * label's text, so a wrap inside a block label counts (its own box is one rect however many lines it holds). */
async function wrappedShelves(page: Page) {
  return page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>("[data-shelf-label]")]
      .filter((label) => label.offsetParent)
      .flatMap((label) => {
        const shown = [...label.children].find((part) => (part as HTMLElement).offsetHeight > 1 && getComputedStyle(part).position !== "absolute") ?? label;
        const range = document.createRange();
        range.selectNodeContents(shown);
        const rects = [...range.getClientRects()].filter((rect) => rect.width > 0);
        const lines = new Set(rects.map((rect) => Math.round(rect.bottom))).size;
        const tile = label.closest("button")!.getBoundingClientRect();
        const right = Math.max(...rects.map((rect) => rect.right));
        return lines > 1 || right > tile.right ? [`${shown.textContent}: ${lines} lines`] : [];
      }),
  );
}
const shelvesOnOneLine = async (page: Page) => expect(await wrappedShelves(page)).toEqual([]);

/** A denied inspector: neutral words only, with none of the item's fields anywhere in the page or its accessibility tree. */
async function expectNothingOf(page: Page, fields: string[]) {
  const dialog = page.getByRole("dialog");
  await expect(dialog).toHaveAccessibleName("Not yours to see");
  await expect(dialog).toHaveAccessibleDescription(/isn't yours to see from here/);
  await expect(dialog.locator("blockquote")).toHaveCount(0);
  await expect(dialog.getByRole("button")).toHaveCount(1);
  await expect(dialog.getByRole("button")).toHaveAccessibleName("Close");
  const dump = await page.evaluate(() => {
    const parts = [document.body.textContent ?? ""];
    for (const el of document.body.querySelectorAll("*")) for (const attr of el.attributes) parts.push(attr.value);
    return parts.join("\n");
  });
  const tree = await page.locator("body").ariaSnapshot();
  for (const field of fields) {
    expect(dump, `the page still holds "${field}"`).not.toContain(field);
    expect(tree, `the accessibility tree still holds "${field}"`).not.toContain(field);
  }
}

async function openKit(page: Page, path = KIT) {
  await lookOn(page);
  await page.goto(path);
  await expect(page.getByRole("heading", { level: 1, name: "New look kit" })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => document.fonts.ready);
}

for (const [device, width] of Object.entries(widths)) {
  for (const scheme of schemes) {
    test.describe(`new look kit, ${device} ${scheme}`, () => {
      test.use({ viewport: { width, height: 900 }, colorScheme: scheme });

      test("every control in its states", async ({ page }) => {
        await openKit(page);
        await noSideScroll(page);
        await barsInCards(page);
        await shelvesOnOneLine(page);
        await expect(page).toHaveScreenshot(`new-look-kit-${device}-${scheme}.png`, { fullPage: true });
        if (SHOTS) await page.screenshot({ path: `${SHOTS}/gallery-${width}-${scheme}.png`, fullPage: true });
        await axe(page, '[data-look="new"]');
      });

      test("a request opened, and closed with Escape", async ({ page }) => {
        await openKit(page);
        const opener = page.getByRole("button", { name: "Open a request" });
        await opener.click();
        const dialog = page.getByRole("dialog", { name: "Send a message to Example Group" });
        await expect(dialog).toBeVisible();
        await expect(dialog).toHaveCSS("opacity", "1");
        // Portalled to the end of <body>, it still carries the scope of the kit that opened it.
        await expect(dialog).toHaveAttribute("data-look", "new");
        await expect(page).toHaveScreenshot(`new-look-inspect-${device}-${scheme}.png`);
        if (SHOTS) await page.screenshot({ path: `${SHOTS}/inspect-${width}-${scheme}.png` });
        await axe(page, '[role="dialog"]');
        await page.keyboard.press("Escape");
        await expect(dialog).toBeHidden();
        await expect(opener).toBeFocused();
      });
    });
  }
}

test.describe("new look kit, interactions", () => {
  test.use({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });

  test("New look is the default and explicitly choosing Classic survives reload", async ({ page }) => {
    await page.goto(KIT);
    await expect(page.getByRole("heading", { level: 1, name: "New look kit" })).toBeVisible();
    const toggle = page.getByRole("switch", { name: "New look" });
    await expect(toggle).toBeChecked();
    await toggle.click();
    await page.reload();
    await expect(toggle).not.toBeChecked();
    await expect(page.getByText("The new look is off")).toBeVisible();
    await expect(page.locator("[data-look]")).toHaveCount(0);
    expect(await page.evaluate(() => localStorage.getItem("dom-look"))).toBe("classic");
    await toggle.click();
    await expect(page.locator('[data-look="new"]')).toHaveCount(1);
    expect(await page.evaluate(() => localStorage.getItem("dom-look"))).toBe("new");
  });

  test("the sheet, a stale request, a denied one and the result after deciding", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Open a change in a sheet" }).click();
    const sheet = page.getByRole("dialog", { name: "Update Alex's tea order" });
    await expect(sheet).toHaveCSS("opacity", "1");
    await expect(sheet.getByRole("group", { name: "Proposed changes" })).toBeVisible();
    await expect(page).toHaveScreenshot("new-look-sheet-desktop-light.png");
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/sheet-1280-light.png` });
    await sheet.getByRole("button", { name: "Approve change" }).click();
    await expect(sheet.getByRole("status")).toContainText("Approved");
    await expect(sheet.getByRole("button", { name: "Approve change" })).toHaveCount(0);
    await sheet.getByRole("button", { name: "Close" }).click();
    await expect(page.getByRole("button", { name: "Open a change in a sheet" })).toBeFocused();

    // A held draft that's out of date: nothing can be decided, and it never grows a cancel.
    await page.getByRole("button", { name: "Out of date", exact: true }).click();
    const stale = page.getByRole("dialog", { name: "Send a message to Example Group" });
    await expect(stale.getByRole("alert")).toHaveText("Out of date: this couldn't refresh. Refresh before deciding.");
    await expect(stale.getByRole("button", { name: "Approve send" })).toBeDisabled();
    await expect(stale.getByRole("button", { name: "Reject" })).toBeDisabled();
    await expect(stale.getByRole("button", { name: /cancel/i })).toHaveCount(0);
    await page.keyboard.press("Escape");

    // Only a send that is actually scheduled can be cancelled, by asking, and it stays askable when out of date.
    await page.getByRole("button", { name: "Scheduled, out of date" }).click();
    const timed = page.getByRole("dialog", { name: "Send the weekly reminder to Book club" });
    await expect(timed.getByRole("button", { name: /Approve|Reject/ })).toHaveCount(0);
    await timed.getByRole("button", { name: "Request cancellation" }).click();
    await expect(timed.getByRole("status")).toContainText("Cancellation requested. It counts once Dom confirms it");
    await page.keyboard.press("Escape");
  });

  // Unique strings for every field of the two hidden requests (GalleryNewLook.svelte): none may reach the page.
  const hidden = [
    "Group message",
    "Send a message to Planning Circle",
    "Asked in Planning Circle at 07:55",
    "Moving Thursday's meeting to the library annex.",
    "Planning Circle gets this text from Dom",
    "Planning Circle",
    "Meet in room 4B",
    "Meet in the library annex",
    "the annex notice goes to",
    "annex",
  ];
  const hiddenNoOrigin = [
    "Shared file",
    "Share the rota with Night Shift",
    "December rota, second draft",
    "Night Shift gets the rota file",
    "Night Shift",
    "Tuesday: Priya",
    "Tuesday: Marcus",
    "the rota goes to",
  ];

  // Both open with a body (diff lines) and an outcome passed in, so a leak through children or result fails too.
  test("denied: nothing of the item is shown or named, with or without an origin", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Not yours to see" }).click();
    await expect(page.getByRole("dialog")).toHaveCSS("opacity", "1");
    await expectNothingOf(page, hidden);
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/denied-1280-light.png` });
    await page.keyboard.press("Escape");

    await page.getByRole("button", { name: "Not yours, no origin" }).click();
    await expectNothingOf(page, hiddenNoOrigin);
    await page.keyboard.press("Escape");
  });

  test("denied: an open inspector that loses access drops everything it showed, and says so", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Access lost while open" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toHaveAccessibleName("Send a message to Planning Circle");
    await expect(dialog.locator("blockquote")).toHaveText("Moving Thursday's meeting to the library annex.");
    await expect(dialog.getByRole("group", { name: "Proposed changes" })).toContainText("Meet in the library annex");
    await dialog.getByRole("button", { name: "Approve send" }).click();
    await expect(dialog.getByRole("status")).toContainText("the annex notice goes to");
    await dialog.getByRole("button", { name: "Withdraw my access (a demo)" }).click();
    await expect(dialog).toHaveAccessibleName("Not yours to see");
    await expect(dialog.locator("[aria-live=polite]")).toHaveText("Access withdrawn. This is no longer yours to see.");
    await expectNothingOf(page, hidden);
    await expect(dialog.getByRole("button", { name: /Approve|Reject/ })).toHaveCount(0);
  });

  test("denied: opened that way, nothing is announced as withdrawn", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Not yours to see" }).click();
    await expect(page.getByRole("dialog")).toHaveAccessibleName("Not yours to see");
    await expect(page.getByRole("dialog").locator("[aria-live=polite]")).toHaveText("");
  });

  test("each waiting request opens its own inspector, with its own actions and outcomes", async ({ page }) => {
    await openKit(page);
    const waiting = page.getByRole("region", { name: "Waiting for you" });
    const cases = [
      {
        row: "Send a message to Example Group",
        kind: "Message",
        effect: "Example Group gets this text",
        approve: ["Approve send", "Approved. Delivery is reported separately"],
        reject: ["Reject", "Rejected. Nothing will be sent"],
      },
      {
        row: "Remember Alex's tea order",
        kind: "Note to remember",
        effect: "Dom keeps this note for your DM only",
        approve: ["Remember it", "Remembered."],
        reject: ["Don't remember", "Not remembered. Nothing was saved"],
      },
      {
        row: "Join the book club chat",
        kind: "Group invite",
        effect: "Dom joins Book club",
        approve: ["Join the chat", "Joined."],
        reject: ["Decline", "Declined. Dom stays out of Book club"],
      },
    ];
    for (const { row, kind, effect, approve, reject } of cases) {
      for (const [action, outcome] of [approve, reject]) {
        await waiting.getByRole("button", { name: row }).click();
        const dialog = page.getByRole("dialog", { name: row });
        await expect(dialog).toBeVisible();
        await expect(dialog).toContainText(kind);
        await expect(dialog).toContainText(effect);
        await expect(dialog.getByRole("button", { name: /cancel/i })).toHaveCount(0);
        await dialog.getByRole("button", { name: action, exact: true }).click();
        await expect(dialog.getByRole("status")).toContainText(outcome);
        await page.keyboard.press("Escape");
        await expect(dialog).toBeHidden();
      }
    }
  });

  test("day bars stay inside their cards at 200% zoom of a 768 px window", async ({ page }) => {
    await page.setViewportSize({ width: 384, height: 900 });
    await openKit(page);
    await noSideScroll(page);
    await barsInCards(page);
    await shelvesOnOneLine(page);
    // The keyboard reaches every bar, and its ring stays inside the card.
    const bars = page.getByRole("group", { name: "Spend this week", exact: true });
    await bars.getByRole("button").first().focus();
    for (let step = 0; step < 6; step++) await page.keyboard.press("Tab");
    await expect(bars.getByRole("button", { name: "Saturday 12 December, $0.12" })).toBeFocused();
    await barsInCards(page);
  });

  test("day bars in a host too narrow for them scroll, and the keyboard brings each one fully into view", async ({ page }) => {
    await openKit(page);
    const bars = page.getByRole("group", { name: "Spend this week", exact: true });
    // A 300 px card leaves 266 px for seven 44 px bars: the strip has to scroll.
    await bars.evaluate((group) => ((group.closest(".border") as HTMLElement).style.width = "300px"));
    const strip = bars.locator("[data-day-strip]");
    expect(await strip.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
    const buttons = bars.getByRole("button");
    await buttons.first().focus();
    for (let index = 0; index < 7; index++) {
      if (index) await page.keyboard.press("Tab");
      const bar = buttons.nth(index);
      await expect(bar).toBeFocused();
      // The bar and its ring (2 px outline, 2 px offset) are inside what the strip shows.
      const clipped = await bar.evaluate((button) => {
        const box = button.getBoundingClientRect();
        const view = button.closest("[data-day-strip]")!.getBoundingClientRect();
        return box.left - 4 < view.left - 0.5 || box.right + 4 > view.right + 0.5 ? `${Math.round(box.left)}-${Math.round(box.right)} in ${Math.round(view.left)}-${Math.round(view.right)}` : "";
      });
      expect(clipped, `${await bar.getAttribute("aria-label")} is clipped`).toBe("");
    }
  });

  test("the one-line check sees a shelf label wrap", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 900 });
    await openKit(page);
    await shelvesOnOneLine(page);
    // Force "Groups" onto two lines: the check has to notice.
    await page.locator("[data-shelf-label]").filter({ hasText: /^Groups$/ }).first().evaluate((label) => (label.style.width = "3ch"));
    expect(await wrappedShelves(page)).toEqual(["Groups: 2 lines"]);
  });

  test("confirm prompts and notifications take the kit's scope", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Forget a note…" }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toHaveAttribute("data-look", "new");
    await expect(confirm).toHaveCSS("opacity", "1");
    // Forgetting can't be undone (FactDrawer), so the prompt promises nothing back.
    await expect(confirm).toContainText("This can't be undone.");
    await expect(confirm).not.toContainText(/undo this|30 days/);
    await expect(page).toHaveScreenshot("new-look-confirm-desktop-light.png");
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/confirm-1280-light.png` });
    await confirm.getByRole("button", { name: "Forget" }).click();
    const toast = page.getByRole("status").filter({ hasText: "Forgotten" }).locator("p");
    await expect(toast).toHaveAttribute("data-look", "new");
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/toast-1280-light.png` });
  });

  test("sections are links: a deep link selects one, and long labels get a named menu", async ({ page }) => {
    await openKit(page, `${KIT}&section=jobs`);
    const today = page.getByRole("navigation", { name: "Today sections" });
    await expect(today.getByRole("link", { name: "Jobs" })).toHaveAttribute("aria-current", "page");
    await today.getByRole("link", { name: "Agenda" }).click();
    await expect(page).toHaveURL(/section=agenda$/);
    await expect(today.getByRole("link", { name: "Agenda" })).toHaveAttribute("aria-current", "page");

    await page.goto(`${KIT}&section=media`);
    const library = page.getByRole("navigation", { name: "Library sections" });
    // The current section stays fully visible inside its row.
    const media = library.getByRole("link", { name: "Photos, voice and video notes" });
    await expect(media).toHaveAttribute("aria-current", "page");
    const [left, right, stripLeft, stripRight] = await media.evaluate((link) => {
      const box = link.getBoundingClientRect();
      const row = link.closest("ul")!.getBoundingClientRect();
      return [box.left, box.right, row.left, row.right];
    });
    expect(left).toBeGreaterThanOrEqual(stripLeft - 1);
    expect(right).toBeLessThanOrEqual(stripRight + 1);
    await library.getByRole("button", { name: "More library sections" }).click();
    const menu = page.getByRole("menu", { name: "More library sections" });
    const visible = await library.getByRole("link").allTextContents();
    const hidden = await menu.getByRole("menuitem").allTextContents();
    expect(hidden.length).toBeGreaterThan(0);
    expect(new Set([...visible, ...hidden].map(text => text.trim())).size).toBe(5);
    expect(visible.length + hidden.length).toBe(5);
    await expect(menu).toHaveAttribute("data-look", "new");
  });

  test("deciding by keyboard: Tab to Approve, Enter, and focus lands on the result", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Open a request" }).focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Send a message to Example Group" });
    await expect(dialog).toBeVisible();
    const approve = dialog.getByRole("button", { name: "Approve send" });
    for (let step = 0; step < 6 && !(await approve.evaluate((el) => el === document.activeElement)); step++) await page.keyboard.press("Tab");
    await expect(approve).toBeFocused();
    await page.keyboard.press("Enter");
    const result = dialog.getByRole("status");
    await expect(result).toContainText("Approved");
    await expect(result).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: "Open a request" })).toBeFocused();
  });

  test("day bars announce the choice, not what the pointer passes over", async ({ page }) => {
    await openKit(page);
    const bars = page.getByRole("group", { name: "Spend this week", exact: true });
    await bars.getByRole("button", { name: "Monday 7 December, $1.18" }).hover();
    await expect(bars).toContainText("Looking at Monday 7 December, $1.18");
    const live = bars.locator("[aria-live]");
    await expect(live).toHaveText("Selected Wednesday 9 December, $2.04");
    await bars.getByRole("button", { name: "Monday 7 December, $1.18" }).click();
    await expect(live).toHaveText("Selected Monday 7 December, $1.18");
  });

  test("the keyboard ring is the new look's own and every target is at least 44 px", async ({ page }) => {
    await openKit(page);
    const row = page.getByRole("region", { name: "Waiting for you" }).getByRole("button").first();
    await row.focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab");
    await expect(row).toBeFocused();
    await expect(row).toHaveCSS("outline-style", "solid");
    await expect(row).toHaveCSS("outline-color", "rgb(35, 80, 184)");
    const small = await page.locator('[data-look="new"]').evaluate((scope) =>
      [...scope.querySelectorAll<HTMLElement>("a[href], button")]
        .filter((el) => el.offsetParent && !el.closest("[data-force]"))
        .map((el) => ({ name: el.getAttribute("aria-label") ?? el.textContent?.trim(), box: el.getBoundingClientRect() }))
        .filter(({ box }) => box.height < 44 || box.width < 44)
        .map(({ name, box }) => `${name}: ${Math.round(box.width)}x${Math.round(box.height)}`),
    );
    expect(small).toEqual([]);
  });
});

// With the switch on, the pages that haven't moved look exactly as they do with it off: the same baselines app.spec.ts
// keeps, captured the same way, with a dialog open on one of them. Only pages whose data no earlier spec changes, so the
// comparison holds in a full run as well as alone. Today and Chat are converted now; their new looks have their own specs.
const unconverted: { name: string; path: string; heading: string; click?: string; full?: boolean }[] = [
  { name: "gallery", path: "/app/gallery", heading: "Component library", full: true },
];
const devices = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
for (const [device, viewport] of Object.entries(devices)) {
  for (const scheme of schemes) {
    test.describe(`converted Chat, ${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme });
      test("chat room switch", async ({ page }) => {
        await lookOn(page);
        await page.goto("/app");
        if (device === "phone") await page.getByRole("button", { name: "All chats" }).click();
        const rooms = page.getByRole("navigation", { name: "Chats" });
        await expect(rooms.getByRole("link", { name: /^Dom/ })).toHaveAttribute("aria-current", "page");
        await rooms.getByRole("link", { name: /^Weekend crew/ }).click();
        await expect(page.locator("[data-chat-title]")).toBeFocused();
        await expect(page.locator("#talk-note")).not.toBeFocused();
        await expect(page).toHaveURL(/chat=-4001/);
      });
    });
    test.describe(`unconverted pages with the new look on, ${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme });
      for (const { name, path, heading, click, full } of unconverted) {
        test(name, async ({ page }) => {
          await lookOn(page);
          await page.clock.setFixedTime(PREVIEW_NOW);
          await page.goto(path);
          await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
          if (click) await page.getByRole("button", { name: click, exact: true }).first().click();
          await page.waitForLoadState("networkidle");
          await page.evaluate(() => document.fonts.ready);
          expect(await page.evaluate(() => localStorage.getItem("dom-look"))).toBe("new");
          await expect(page.locator("[data-look]")).toHaveCount(0);
          if (!full) {
            const height = await page.evaluate(() => document.documentElement.scrollHeight);
            await page.setViewportSize({ width: viewport.width, height: Math.max(viewport.height, height) });
          }
          await expect(page).toHaveScreenshot(`${name}-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")], fullPage: full });
        });
      }
    });
  }
}
