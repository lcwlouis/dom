import { test } from "./classic";
import { expect, type Page, type Route } from "@playwright/test";
import type { Reminder } from "../src/lib/api";

// Session expiry hides private content (i133). The middleware marks a lapsed sign-in with `X-Dom-Session: expired`;
// only that header clears the page. Any other 403 (a route's JSON refusal, another plain-text refusal) shows its reason
// and leaves the page, its dialogs and what was typed alone. The Reminders page is the fixture: its data is fixed here
// and every write is answered by the test.
const row = (id: string, text: string, extra: Partial<Reminder> = {}): Reminder => ({
  id, text, due: "2026-11-23 08:00", importance: "normal", repeat: "", status: "active", undeliverable: false,
  created_at: `2026-11-20T09:${id.slice(1)}:00+00:00`, needs_time: false, ...extra,
});
const rows = [
  row("r01", "Check train times for Saturday"),
  row("r04", "Call the bank about the card", { due: "2026-11-21 10:00", status: "done", needs_time: true }),
];
const EXPIRED = { status: 403, contentType: "text/plain", headers: { "X-Dom-Session": "expired" }, body: "Forbidden" };

async function remindersFixture(page: Page, write: (route: Route) => Promise<void> | void = (route) => route.fulfill({ json: { ok: true, message: "Done.", linked: null, reminders: rows } })) {
  await page.route("**/api/work/reminders", (route) => route.fulfill({ json: { ok: true, message: "", linked: null, reminders: rows } }));
  await page.route("**/api/work/reminders/*", write);
}

const UNVERIFIED = { status: 503, contentType: "text/plain", headers: { "X-Dom-Session": "unverified" }, body: "Couldn't check your sign-in. Try again." };
const kept = (page: Page) => page.evaluate(() => (window as unknown as { __domKeptSize(): number }).__domKeptSize());
const search = (page: Page) => page.getByRole("searchbox");

test.describe("session expiry", () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test("expiring with a dialog open, a draft typed and a read in flight leaves only the sign-in prompt", async ({ page }) => {
    await page.clock.install();
    await remindersFixture(page);
    // The shell polls every ten seconds: the first poll is held (a read in flight), the second is refused as expired,
    // and the held one then answers late, with text that must never reach the page.
    let polls = 0;
    let late: Route | undefined;
    await page.route("**/api/shell", async (route) => {
      polls++;
      if (polls === 2) late = route;
      else if (polls === 3) await route.fulfill(EXPIRED);
      else await route.fallback();
    });
    await page.goto("/app/work/reminders");
    await page.getByRole("tab", { name: /^Done/ }).click();
    await page.getByRole("listitem").filter({ hasText: "Call the bank" }).getByRole("button", { name: /^Actions for reminder/ }).click();
    await page.getByRole("menuitem", { name: /^Reinstate reminder/ }).click();
    const dialog = page.getByRole("alertdialog");
    await search(page).fill("grey cat");
    await dialog.getByLabel("New time").fill("2026-11-27T09:30");
    await expect(dialog.getByLabel("New time")).toHaveValue("2026-11-27T09:30");

    await page.clock.fastForward(10_000); // poll 2: held
    await expect.poll(() => late !== undefined).toBe(true);
    await page.clock.fastForward(10_000); // poll 3: expired
    await expect(page.getByRole("alert")).toContainText("Dashboard access expired");
    await expect(page.getByRole("button", { name: "Reload to sign in" })).toBeVisible();
    await expect(page.getByText("Anything you had typed and not sent is lost.")).toBeVisible();

    // the held read answers now, with a status line that would show on the page if a late answer were let in
    const real = await page.request.get("/api/shell");
    const answer = await real.json();
    await late!.fulfill({ json: { ...answer, waiting: 9, status: { ...answer.status, line: "LATE-ANSWER-LINE" } } });
    await page.clock.fastForward(10_000);
    await page.waitForTimeout(200);

    const gone = ["Call the bank", "Check train times", "Reinstate this reminder", "New time", "2026-11-27", "grey cat", "LATE-ANSWER-LINE", "Reminders"];
    const text = await page.locator("body").innerText();
    const tree = await page.locator("body").ariaSnapshot();
    for (const secret of gone) {
      expect(text, `visible text still has ${secret}`).not.toContain(secret);
      expect(tree, `accessibility tree still has ${secret}`).not.toContain(secret);
    }
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    await expect(page.getByRole("navigation")).toHaveCount(0);
    expect(await page.title()).toBe("Dom");
    // The address named what was open (the reminders page, the search): it goes too, and Reload starts at /app.
    const address = new URL(page.url());
    expect(address.pathname + address.search + address.hash).toBe("/app");
  });

  test("an expired write clears the page the same way, and says nothing else", async ({ page }) => {
    await remindersFixture(page, (route) => route.fulfill(EXPIRED));
    await page.goto("/app/work/reminders");
    await page.getByRole("listitem").filter({ hasText: "Check train times" }).getByRole("button", { name: /^Actions for reminder/ }).click();
    await page.getByRole("menuitem", { name: /^Cancel reminder/ }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Cancel reminder" }).click();
    await expect(page.getByRole("button", { name: "Reload to sign in" })).toBeVisible();
    expect(await page.locator("body").innerText()).not.toContain("Check train times");
    await expect(page.getByRole("status").filter({ hasText: /expired|Request failed/ })).toHaveCount(0);
  });

  for (const [name, refusal, reason] of [
    ["a route's own 403, with its reason", { status: 403, json: { detail: "That reminder can't be cancelled from here." } }, "That reminder can't be cancelled from here."],
    ["another plain-text 403 without the marker", { status: 403, contentType: "text/plain", body: "Forbidden" }, "Request failed (403)."],
  ] as const) {
    test(`a refused write (${name}) shows its reason and keeps the page and what was typed`, async ({ page }) => {
      await remindersFixture(page, (route) => route.fulfill(refusal));
      await page.goto("/app/work/reminders");
      await search(page).fill("grey cat");
      await page.getByRole("listitem").filter({ hasText: "Check train times" }).getByRole("button", { name: /^Actions for reminder/ }).click();
      await page.getByRole("menuitem", { name: /^Cancel reminder/ }).click();
      await page.getByRole("alertdialog").getByRole("button", { name: "Cancel reminder" }).click();
      await expect(page.getByRole("status").filter({ hasText: reason })).toBeVisible();
      await expect(page.getByRole("listitem").filter({ hasText: "Check train times" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Reload to sign in" })).toHaveCount(0);
      await expect(search(page)).toHaveValue("grey cat");
    });
  }

  // Cloudflare Access answers before Dom does once its own session lapses: a 401 for a request that sends
  // X-Requested-With, with none of Dom's headers.
  test("a 401 from Cloudflare Access counts as expiry, and every fetch asks for it with X-Requested-With", async ({ page }) => {
    await remindersFixture(page);
    const asked: (string | undefined)[] = [];
    let lapsed = false;
    await page.route("**/api/shell", (route) => {
      asked.push(route.request().headers()["x-requested-with"]);
      return lapsed ? route.fulfill({ status: 401, contentType: "text/plain", body: "Unauthorized" }) : route.fallback();
    });
    await page.goto("/app/work/reminders");
    await expect(page.getByRole("listitem").filter({ hasText: "Check train times" })).toBeVisible();
    expect(asked[0]).toBe("XMLHttpRequest");
    lapsed = true;
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); // a tab coming back asks at once
    await expect(page.getByRole("button", { name: "Reload to sign in" })).toBeVisible();
    expect(await page.locator("body").innerText()).not.toContain("Check train times");
  });

  test("a sign-in that couldn't be checked says so and leaves the page and its drafts alone", async ({ page }) => {
    await remindersFixture(page);
    let down = false;
    await page.route("**/api/shell", (route) => (down ? route.fulfill(UNVERIFIED) : route.fallback()));
    await page.goto("/app/work/reminders");
    await search(page).fill("grey cat");
    down = true;
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(page.getByRole("status").filter({ hasText: "Couldn't check your sign-in" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Reload to sign in" })).toHaveCount(0);
    await expect(page.getByRole("listitem").filter({ hasText: "Check train times" })).toBeVisible();
    await expect(search(page)).toHaveValue("grey cat");
  });

  test("expiry empties the remembered reads, and a read that was in flight can't fill them again", async ({ page }) => {
    await remindersFixture(page);
    let lapsed = false;
    await page.route("**/api/shell", (route) => (lapsed ? route.fulfill(EXPIRED) : route.fallback()));
    let held: Route | undefined;
    await page.route("**/api/work/jobs", (route) => (held = route));
    await page.goto("/app/work/reminders");
    await expect.poll(() => kept(page)).toBeGreaterThan(0); // the page's own read is remembered
    await page.evaluate(() => { history.pushState({}, "", "/app/work/jobs"); dispatchEvent(new PopStateEvent("popstate")); });
    await expect.poll(() => held !== undefined).toBe(true); // Jobs' read, begun and not answered
    lapsed = true;
    // A shell read already on its way joins the tab's refresh (identical reads in flight share one request) and
    // answers from before the lapse: ask again until a read that began after it comes back expired.
    await expect(async () => {
      await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
      await expect(page.getByRole("button", { name: "Reload to sign in" })).toBeVisible({ timeout: 1_000 });
    }).toPass({ timeout: 10_000 });
    expect(await kept(page)).toBe(0);
    await held!.fallback(); // let it through to the real preview Dom: it answers 200, after the expiry
    await page.waitForTimeout(500);
    expect(await kept(page)).toBe(0);
  });

  // The setup wizard's own app answers 401 when the sign-in link is missing: that is its business, not an expiry.
  test("setup mode's 401 is not an expiry", async ({ page }) => {
    await page.route("**/api/onboarding/state", (route) => route.fulfill({ status: 401, contentType: "text/plain", body: "Sign in with the link from dom dashboard-link." }));
    await page.goto("/app/onboarding");
    await page.waitForTimeout(500);
    await expect(page.getByRole("button", { name: "Reload to sign in" })).toHaveCount(0);
  });
});
