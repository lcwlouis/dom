import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
import type { Service, ServicesView, StudioDiagnostics } from "../src/lib/api";

// Settings → Services → Local studio: its version and why it last refused a request. The fictional Dom has no studio,
// so each test hands the real page the view a set-up one gives (tests/test_studio_diagnostics.py checks the server).
const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const REPORTED: StudioDiagnostics = { version: "0.15.0", version_state: "reported", last_refusal: null };

async function studio(page: Page, diagnostics: StudioDiagnostics | null, change: Partial<Service> = {}) {
  const reads: string[] = [];
  await page.clock.setFixedTime(PREVIEW_NOW);
  await page.route("**/api/services", async (route) => {
    reads.push(route.request().method());
    const view: ServicesView = await (await route.fetch()).json();
    Object.assign(view.services.find((service) => service.id === "studio")!, {
      state: "ok", detail: "Connected and ready.", configured: true, connected: true, permitted: true, working: true,
      diagnostics, ...change,
    });
    await route.fulfill({ json: view });
  });
  await page.goto("/app/system?section=services");
  return { reads, card: page.getByRole("region", { name: "Local studio" }) };
}

const fact = (page: Page, name: string) =>
  page.locator("[data-studio-diagnostics] dl > div").filter({ has: page.getByText(name, { exact: true }) }).locator("dd");

for (const look of ["new", "classic"] as const) {
  test(`${look} look: the studio card names its version and the last refusal, and asks nothing more`, async ({ page }) => {
    await page.addInitScript((value) => localStorage.setItem("dom-look", value), look);
    const { reads, card } = await studio(page, {
      ...REPORTED, last_refusal: { reason: "low_memory", request: "photo", at: "2026-11-22T20:25:00+00:00" },
    });
    await expect(card.locator("[data-studio-diagnostics]")).toBeVisible();
    await expect(fact(page, "Version")).toHaveText("0.15.0");
    await expect(fact(page, "Last refusal")).toHaveText(/^Not enough free memory · Photo · 5 min\.? ago$/);
    // Only the studio has them, and an open page reads its services once.
    await expect(page.locator("[data-studio-diagnostics]")).toHaveCount(1);
    expect(reads).toEqual(["GET"]);
    const axe = await new AxeBuilder({ page }).include("[data-studio-diagnostics]").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
    expect(axe.violations.map((violation) => violation.id)).toEqual([]);
  });
}

for (const [name, diagnostics, version, refusal] of [
  ["a studio that gives no version", { ...REPORTED, version: null, version_state: "unreported" }, "Not reported", "None recorded"],
  ["a studio not checked yet", { ...REPORTED, version: null, version_state: "waiting" }, "Waiting for a good health check", "None recorded"],
  ["an away studio that refused the token", {
    version: null, version_state: "away", last_refusal: { reason: "token", request: "health", at: "2026-11-22T20:29:50+00:00" },
  }, "Unavailable while the studio is away", "It refused the token · Health check · now"],
  ["a studio waiting for a restart", { ...REPORTED, version: null, version_state: "not_running" },
    "Unavailable until Dom restarts", "Unavailable until Dom restarts"],
] as [string, StudioDiagnostics, string, string][]) {
  test(`unavailable states are named: ${name}`, async ({ page }) => {
    await studio(page, diagnostics);
    await expect(fact(page, "Version")).toHaveText(version);
    await expect(fact(page, "Last refusal")).toHaveText(refusal);
  });
}

test("a studio that is off shows no diagnostics", async ({ page }) => {
  const { card } = await studio(page, null, { state: "off", detail: "The studio is off." });
  await expect(card.getByText("The studio is off.")).toBeVisible();
  await expect(page.locator("[data-studio-diagnostics]")).toHaveCount(0);
});

test("a Test shows the version it just heard, and a failed one leaves what was known", async ({ page }) => {
  const answers = [
    { ok: true, detail: "The studio answered.", latency_ms: 90, version: "0.16.0" },
    { ok: false, detail: "Could not reach the studio.", latency_ms: 90, version: null },
  ];
  await page.route("**/api/services/test", (route) => route.fulfill({ json: answers.shift() }));
  const { card } = await studio(page, REPORTED);
  await expect(fact(page, "Version")).toHaveText("0.15.0");
  await card.getByRole("button", { name: "Test Local studio" }).click();
  await expect(fact(page, "Version")).toHaveText("0.16.0");
  await card.getByRole("button", { name: "Test Local studio" }).click();
  await expect(card.getByText("Could not reach the studio.")).toBeVisible();
  await expect(fact(page, "Version")).toHaveText("0.15.0");
});

test("on a phone the diagnostics fit the opened card", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 });
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  await studio(page, { ...REPORTED, version: null, version_state: "away",
    last_refusal: { reason: "invalid_request", request: "special", at: "2026-11-22T18:30:00+00:00" } });
  await page.locator("[data-mobile-row] > button").filter({ hasText: "Local studio" }).click();
  await expect(fact(page, "Last refusal")).toHaveText(/^It didn't accept the request · Special video note · 2 hr\.? ago$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
});
