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

/** The shelves' labels each fit on one line, clear of the check. */
async function shelvesOnOneLine(page: Page) {
  const wrapped = await page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>("[data-shelf-label]")]
      .filter((label) => label.offsetParent)
      .flatMap((label) => {
        const shown = [...label.children].find((part) => (part as HTMLElement).offsetHeight > 1 && getComputedStyle(part).position !== "absolute") ?? label;
        const lines = shown.getClientRects().length;
        const tile = label.closest("button")!.getBoundingClientRect();
        const box = shown.getBoundingClientRect();
        return lines > 1 || box.right > tile.right ? [`${shown.textContent}: ${lines} lines`] : [];
      }),
  );
  expect(wrapped).toEqual([]);
}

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

  test("off by default: the kit page says so and nothing is scoped", async ({ page }) => {
    await page.goto(KIT);
    await expect(page.getByRole("heading", { level: 1, name: "New look kit" })).toBeVisible();
    await expect(page.getByText("The new look is off")).toBeVisible();
    await expect(page.locator("[data-look]")).toHaveCount(0);
    await page.getByRole("switch", { name: "New look" }).click();
    await expect(page.locator('[data-look="new"]')).toHaveCount(1);
    expect(await page.evaluate(() => localStorage.getItem("dom-look"))).toBe("new");
    await page.getByRole("switch", { name: "New look" }).click();
    await expect(page.locator("[data-look]")).toHaveCount(0);
    expect(await page.evaluate(() => localStorage.getItem("dom-look"))).toBe("classic");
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
  ];
  const hiddenNoOrigin = ["Shared file", "Share the rota with Night Shift", "December rota, second draft", "Night Shift gets the rota file", "Night Shift"];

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

  test("denied: an open inspector that loses access drops everything it showed", async ({ page }) => {
    await openKit(page);
    await page.getByRole("button", { name: "Access lost while open" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toHaveAccessibleName("Send a message to Planning Circle");
    await expect(dialog.locator("blockquote")).toHaveText("Moving Thursday's meeting to the library annex.");
    await expect(dialog).toHaveAccessibleName("Not yours to see");
    await expectNothingOf(page, hidden);
    await expect(dialog.getByRole("button", { name: /Approve|Reject/ })).toHaveCount(0);
  });

  test("each waiting request opens its own inspector, with its own actions and outcomes", async ({ page }) => {
    await openKit(page);
    const waiting = page.getByRole("region", { name: "Waiting for you" });
    const cases = [
      { row: "Send a message to Example Group", kind: "Message", approve: "Approve send", reject: "Reject", done: "Approved. Delivery is reported separately", effect: "Example Group gets this text" },
      { row: "Remember Alex's tea order", kind: "Note to remember", approve: "Remember it", reject: "Don't remember", done: "Remembered.", effect: "Dom keeps this note for your DM only" },
      { row: "Join the book club chat", kind: "Group invite", approve: "Join the chat", reject: "Decline", done: "Joined.", effect: "Dom joins Book club" },
    ];
    for (const { row, kind, approve, reject, done, effect } of cases) {
      await waiting.getByRole("button", { name: row }).click();
      const dialog = page.getByRole("dialog", { name: row });
      await expect(dialog).toBeVisible();
      await expect(dialog).toContainText(kind);
      await expect(dialog).toContainText(effect);
      await expect(dialog.getByRole("button", { name: reject, exact: true })).toBeEnabled();
      await expect(dialog.getByRole("button", { name: /cancel/i })).toHaveCount(0);
      await dialog.getByRole("button", { name: approve }).click();
      await expect(dialog.getByRole("status")).toContainText(done);
      await page.keyboard.press("Escape");
      await expect(dialog).toBeHidden();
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
    // The current section is scrolled into view inside its row.
    const media = library.getByRole("link", { name: "Photos, voice and video notes" });
    await expect(media).toHaveAttribute("aria-current", "page");
    const [left, right, stripLeft, stripRight] = await media.evaluate((link) => {
      const box = link.getBoundingClientRect();
      const row = link.closest("ul")!.getBoundingClientRect();
      return [box.left, box.right, row.left, row.right];
    });
    expect(left).toBeGreaterThanOrEqual(stripLeft - 1);
    expect(right).toBeLessThanOrEqual(stripRight + 1);
    await library.getByRole("button", { name: "All library sections" }).click();
    const menu = page.getByRole("menu", { name: "All library sections" });
    await expect(menu.getByRole("menuitem")).toHaveCount(5);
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
// comparison holds in a full run as well as alone.
const unconverted: { name: string; path: string; heading: string; click?: string; full?: boolean }[] = [
  { name: "home", path: "/app/today", heading: "Good evening." },
  { name: "chat-switcher", path: "/app", heading: "Dom", click: "Switch chat: Your DM" },
  { name: "gallery", path: "/app/gallery", heading: "Component library", full: true },
];
const devices = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
for (const [device, viewport] of Object.entries(devices)) {
  for (const scheme of schemes) {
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
