import AxeBuilder from "@axe-core/playwright";
import { test } from "./classic";
import { expect, type Page } from "@playwright/test";
import type { Reminder } from "../src/lib/api";
import { PREVIEW_PORT as PORT } from "./preview";

// The Reminders page: Upcoming (with Repeating), Done and Cancelled as tabs, each row's ⋯ menu, reinstate, and the bulk
// actions behind Select. The page's data is fixed here and every write is
// answered by the test, so no other screen sees a reminder move (the server-side rules are tested in tests/).
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
const row = (id: string, text: string, extra: Partial<Reminder> = {}): Reminder => ({
  id, text, due: "2026-11-23 08:00", importance: "normal", repeat: "", status: "active", undeliverable: false,
  created_at: `2026-11-20T09:${id.slice(1)}:00+00:00`, needs_time: false, ...extra,
});
const fixture = (): Reminder[] => [
  row("r01", "Check train times for Saturday"),
  row("r02", "Pack a charger", { due: "2026-11-24 18:30", importance: "critical" }),
  row("r03", "Water the plants", { due: "2026-11-23 21:45", repeat: "weekly" }),
  row("r04", "Call the bank about the card", { due: "2026-11-21 10:00", status: "done", needs_time: true }),
  row("r05", "Return the library books", { due: "2026-11-20 17:00", status: "done", needs_time: true }),
  row("r06", "Book the dentist", { due: "2026-11-26 09:00", status: "cancelled" }),
  row("r07", "Stretch", { due: "2026-11-25 07:30", status: "cancelled", repeat: "daily" }),
];

type Write = { path: string; body: Record<string, unknown> };

/** Serve the page from `rows` and answer each write the way the server would: reinstated rows turn active. */
async function remindersFixture(page: Page, rows: Reminder[] = fixture()) {
  const writes: Write[] = [];
  const reply = (message: string) => ({ ok: true, message, linked: null, reminders: rows });
  await page.route("**/api/work/reminders", (route) => route.fulfill({ json: reply("") }));
  await page.route("**/api/work/reminders/*", async (route) => {
    const path = new URL(route.request().url()).pathname.split("/").pop()!;
    const body = route.request().postDataJSON();
    writes.push({ path, body });
    const ids: string[] = body.items ? body.items.map((item: { id: string }) => item.id) : [body.id];
    const action = path === "bulk" ? body.action : path;
    for (const item of rows) {
      if (!ids.includes(item.id)) continue;
      if (action === "reinstate") Object.assign(item, { status: "active", needs_time: false, due: body.when ? body.when.replace("T", " ") : item.due });
      if (action === "cancel") item.status = "cancelled";
    }
    if (action === "delete") rows.splice(0, rows.length, ...rows.filter((item) => !ids.includes(item.id)));
    await route.fulfill({ json: reply(`Done: ${action}.`) });
  });
  return writes;
}

const tabs = (page: Page) => page.getByRole("main").getByRole("tab");
const item = (page: Page, text: string) => page.getByRole("listitem").filter({ hasText: text });
const toolbar = (page: Page) => page.getByRole("toolbar", { name: "Selected reminders" });
/** Choose `action` from a row's ⋯ menu. */
async function act(page: Page, text: string, action: RegExp) {
  await item(page, text).getByRole("button", { name: /^Actions for reminder/ }).click();
  await page.getByRole("menuitem", { name: action }).click();
}

async function watch(page: Page) {
  const problems: string[] = [];
  page.on("console", (message) => {
    if (/Content Security Policy|Refused to/i.test(message.text())) problems.push(message.text());
  });
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.host !== `127.0.0.1:${PORT}`) problems.push(`external request: ${url.origin}`);
  });
  return problems;
}

for (const [device, viewport] of Object.entries(viewports)) {
  for (const colorScheme of ["light", "dark"] as const) {
    test.describe(`reminders, ${device} ${colorScheme}`, () => {
      test.use({ viewport, colorScheme });

      test("upcoming and repeating show first, done and cancelled are tabs, and each row's actions sit behind ⋯", async ({ page }, info) => {
        const problems = await watch(page);
        await remindersFixture(page);
        await page.goto("/app/work/reminders");
        await expect(tabs(page)).toHaveText(["Upcoming 3", "Done 2", "Cancelled 2"]);
        await expect(page.getByRole("list", { name: "Upcoming" }).getByRole("listitem")).toHaveCount(2);
        await expect(page.getByRole("list", { name: "Repeating" }).getByRole("listitem")).toHaveCount(1);
        await expect(page.getByRole("list", { name: "Done" })).toBeHidden();
        // No checkboxes or bulk bar until Select, and no buttons on the rows but the ⋯ menu.
        await expect(page.getByRole("checkbox")).toHaveCount(0);
        await expect(toolbar(page)).toHaveCount(0);
        await expect(item(page, "Water the plants").getByRole("button")).toHaveCount(1);
        expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
        await page.screenshot({ path: info.outputPath(`reminders-upcoming-${device}-${colorScheme}.png`), fullPage: true });
        await item(page, "Water the plants").getByRole("button", { name: "Actions for reminder Water the plants" }).click();
        await expect(page.getByRole("menuitem")).toHaveText(["Cancel reminder", "Delete reminder"]);
        await page.keyboard.press("Escape");
        // An active one repeats on its own list; a cancelled repeating one stays with the cancelled.
        await tabs(page).filter({ hasText: "Cancelled" }).click();
        await expect(page.getByRole("list", { name: "Cancelled" }).getByRole("listitem").filter({ hasText: "Stretch" })).toHaveCount(1);
        await item(page, "Book the dentist").getByRole("button", { name: /^Actions for reminder/ }).click();
        await expect(page.getByRole("menuitem")).toHaveText(["Reinstate reminder", "Delete reminder"]);
        await page.keyboard.press("Escape");
        await page.getByRole("button", { name: "Select", exact: true }).click();
        await expect(toolbar(page)).toBeVisible();
        await expect(page.getByRole("list", { name: "Cancelled" }).getByRole("checkbox")).toHaveCount(2);
        // The ⋯ glyph's tooltip, back on focus after its menu closed, isn't part of the page.
        await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
        await page.mouse.move(0, 0);
        await expect(page.locator("[data-bits-floating-content-wrapper]")).toHaveCount(0);
        expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
        await page.screenshot({ path: info.outputPath(`reminders-select-${device}-${colorScheme}.png`), fullPage: true });
        expect(problems).toEqual([]);
      });
    });
  }
}

test.describe("reminders: reinstate and the bulk actions", () => {
  test.use({ viewport: viewports.desktop });

  test("a cancelled reminder still ahead comes back from its menu, and no dialog", async ({ page }) => {
    const writes = await remindersFixture(page);
    await page.goto("/app/work/reminders");
    await tabs(page).filter({ hasText: "Cancelled" }).click();
    await act(page, "Book the dentist", /^Reinstate reminder/);
    await tabs(page).filter({ hasText: "Upcoming" }).click();
    await expect(page.getByRole("list", { name: "Upcoming" }).getByRole("listitem").filter({ hasText: "Book the dentist" })).toHaveCount(1);
    expect(writes).toEqual([{ path: "reinstate", body: { id: "r06", expected: "2026-11-20T09:06:00+00:00" } }]);
    await expect(page.getByRole("status").filter({ hasText: "Done: reinstate." })).toBeVisible();
  });

  test("cancelling one from its menu asks first", async ({ page }) => {
    const writes = await remindersFixture(page);
    await page.goto("/app/work/reminders");
    await act(page, "Pack a charger", /^Cancel reminder/);
    await page.getByRole("alertdialog").getByRole("button", { name: "Cancel reminder" }).click();
    expect(writes).toEqual([{ path: "cancel", body: { id: "r02", expected: "2026-11-20T09:02:00+00:00" } }]);
    await expect(tabs(page)).toHaveText(["Upcoming 2", "Done 2", "Cancelled 3"]);
  });

  test("a done one-off asks for a new time and sends it", async ({ page }, info) => {
    const writes = await remindersFixture(page);
    await page.goto("/app/work/reminders");
    await tabs(page).filter({ hasText: "Done" }).click();
    await act(page, "Call the bank", /^Reinstate reminder/);
    const dialog = page.getByRole("alertdialog");
    await expect(dialog.getByText("Its time has passed")).toBeVisible();
    const confirm = dialog.getByRole("button", { name: "Reinstate reminder" });
    await expect(confirm).toBeDisabled();
    await page.screenshot({ path: info.outputPath("reminders-new-time.png"), animations: "disabled" }); // the dialog's fade-in, finished
    await dialog.getByLabel("New time").fill("2026-11-27T09:30");
    await confirm.click();
    await expect(dialog).toBeHidden();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toMatchObject({ id: "r04", when: "2026-11-27T09:30" });
    await tabs(page).filter({ hasText: "Upcoming" }).click();
    await expect(page.getByRole("list", { name: "Upcoming" }).getByRole("listitem").filter({ hasText: "Call the bank" })).toHaveCount(1);
  });

  test("keeping a one-off as it is sends nothing", async ({ page }) => {
    const writes = await remindersFixture(page);
    await page.goto("/app/work/reminders");
    await tabs(page).filter({ hasText: "Done" }).click();
    await act(page, "Return the library", /^Reinstate reminder/);
    await page.getByRole("alertdialog").getByRole("button", { name: "Keep it as it is" }).click();
    await expect(page.getByRole("alertdialog")).toBeHidden();
    expect(writes).toEqual([]);
  });

  test("select several, then reinstate only what can come back as it was", async ({ page }, info) => {
    const writes = await remindersFixture(page, [
      ...fixture(),
      row("r08", "Renew the bus pass", { due: "2026-11-21 09:00", status: "cancelled", needs_time: true }),
    ]);
    await page.goto("/app/work/reminders");
    await tabs(page).filter({ hasText: "Cancelled" }).click();
    await page.getByRole("button", { name: "Select", exact: true }).click();
    await expect(page.getByRole("button", { name: "Select", exact: true })).toHaveAttribute("aria-pressed", "true");
    await toolbar(page).getByText("Select all").click();
    await expect(toolbar(page).getByText("3 selected")).toBeVisible();
    // The cancelled one-off whose time has passed needs its own new time (reinstate 2); all three can go.
    const reinstate = toolbar(page).getByRole("button", { name: "Reinstate 2 reminders selected" });
    await expect(toolbar(page).getByRole("button", { name: "Delete 3 reminders selected" })).toBeEnabled();
    await expect(toolbar(page).getByRole("button", { name: /^Cancel/ })).toHaveCount(0);
    await page.screenshot({ path: info.outputPath("reminders-selected.png") });
    await reinstate.click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog.getByText("needs a new time, so reinstate it by itself")).toBeVisible();
    await dialog.getByRole("button", { name: "Reinstate reminders" }).click();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toEqual({
      action: "reinstate",
      items: [{ id: "r06", expected: "2026-11-20T09:06:00+00:00" }, { id: "r07", expected: "2026-11-20T09:07:00+00:00" }],
    });
    await expect(toolbar(page).getByText("None selected")).toBeVisible();
    await tabs(page).filter({ hasText: "Upcoming" }).click();
    await expect(page.getByRole("list", { name: "Repeating" }).getByRole("listitem").filter({ hasText: "Stretch" })).toHaveCount(1);
  });

  test("select several, then cancel or delete them after one confirm", async ({ page }) => {
    const writes = await remindersFixture(page);
    await page.goto("/app/work/reminders");
    await page.getByRole("button", { name: "Select", exact: true }).click();
    await item(page, "Check train times").getByRole("checkbox").check();
    await item(page, "Pack a charger").getByRole("checkbox").check();
    await toolbar(page).getByRole("button", { name: "Cancel 2 reminders selected" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Cancel reminders" }).click();
    await expect(tabs(page).filter({ hasText: "Cancelled" })).toHaveText("Cancelled 4");
    // Changing tabs starts a new selection.
    await item(page, "Water the plants").getByRole("checkbox").check();
    await tabs(page).filter({ hasText: "Done" }).click();
    await expect(toolbar(page).getByText("None selected")).toBeVisible();
    await item(page, "Call the bank").getByRole("checkbox").check();
    await item(page, "Return the library").getByRole("checkbox").check();
    await toolbar(page).getByRole("button", { name: "Delete 2 reminders selected" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Delete reminders" }).click();
    await expect(page.getByText("Call the bank")).toHaveCount(0);
    expect(writes.map((write) => [write.path, write.body.action])).toEqual([["bulk", "cancel"], ["bulk", "delete"]]);
    expect((writes[1].body.items as { id: string }[]).map((entry) => entry.id)).toEqual(["r04", "r05"]);
    // Select again ends selecting: the checkboxes and the bar go.
    await page.getByRole("button", { name: "Select", exact: true }).click();
    await expect(toolbar(page)).toHaveCount(0);
    await expect(page.getByRole("checkbox")).toHaveCount(0);
  });

  test("with only done and cancelled reminders, Upcoming says nothing is coming", async ({ page }) => {
    await remindersFixture(page, fixture().filter((entry) => entry.status !== "active"));
    await page.goto("/app/work/reminders");
    await expect(tabs(page)).toHaveText(["Upcoming 0", "Done 2", "Cancelled 2"]);
    await expect(page.getByText("Nothing coming up.", { exact: false })).toBeVisible();
  });
});
