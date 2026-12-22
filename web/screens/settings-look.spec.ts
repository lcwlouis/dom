import { expect, test } from "@playwright/test";
import type { SpendView } from "../src/lib/api";

const system = "/app/system";
const spend = system + "/spend";
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.getItem("dom-look") || localStorage.setItem("dom-look", "new"));
});

test("caps keep the complete draft on failure and require review on conflict", async ({ page }) => {
  let saved!: SpendView;
  await page.route("**/api/spend", async route => {
    saved = await (await route.fetch()).json();
    saved.cap_owner_dm = true;
    saved.month.cap = 20;
    await route.fulfill({ json: saved });
  });
  const writes: unknown[] = [];
  await page.route("**/api/spend/caps", async route => {
    writes.push(route.request().postDataJSON());
    await route.fulfill({ status: writes.length === 1 ? 422 : 409, json: { detail: "Refused" } });
  });
  await page.goto(spend);
  const daily = page.locator("#cap-daily");
  const save = page.getByRole("button", { name: "Save caps" });
  await daily.fill("21");
  await expect(save).toBeDisabled();
  await daily.fill("2.50");
  await save.click();
  await expect(save).toBeEnabled();
  await expect(daily).toHaveValue("2.50");
  expect(writes[0]).toEqual({
    revision: saved.revision, daily_spend_cap_usd: 2.5, monthly_spend_cap_usd: 20, cap_owner_dm: true,
    area_caps: Object.fromEntries(saved.areas.map(a => [a.area, a.cap || null])),
  });
  await daily.fill("0");
  await page.locator("#cap-monthly").fill("");
  await save.click();
  await expect(page.getByText(/Review the latest limits/)).toBeVisible();
  expect(writes[1]).toMatchObject({ daily_spend_cap_usd: 0, monthly_spend_cap_usd: 0 });
  await expect(daily).toHaveValue("0");
  await expect(save).toBeDisabled();
});

test("days match the table by keyboard including estimates, zero and reached limits", async ({ page }) => {
  await page.route("**/api/spend", async route => {
    const data: SpendView = await (await route.fetch()).json();
    Object.assign(data.today, { cap: 5, spent: 5, left: 0 });
    data.month.cap = null;
    Object.assign(data.daily[0], { estimated: true, spent: 0, areas: {} });
    await route.fulfill({ json: data });
  });
  await page.goto(spend);
  await expect(page.getByText(/Cap reached/)).toBeVisible();
  await expect(page.getByText("No monthly cap.")).toBeVisible();
  await page.getByText("Show as a table").click();
  const days = page.getByRole("group", { name: "Daily spend" }).getByRole("button");
  await expect(days).toHaveCount(30);
  await days.first().focus();
  for (let i = 0; i < 30; i++) {
    const row = page.locator("tbody tr").nth(29 - i);
    const date = await row.locator("th").innerText();
    const total = (await row.locator("td").last().innerText()).replace(/\s+/g, " ");
    await expect(days.nth(i)).toBeFocused();
    await expect(days.nth(i)).toHaveAccessibleName(date + ", " + total);
    await page.keyboard.press("Enter");
    await expect(days.nth(i)).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Tab");
  }
  await expect(days.first()).toHaveAccessibleName(/≈ estimated \$0.00/);
});

test("empty series has no invented days", async ({ page }) => {
  await page.route("**/api/spend", async route => route.fulfill({ json: { ...await (await route.fetch()).json(), daily: [] } }));
  await page.goto(spend);
  await expect(page.getByText("No daily records yet.")).toBeVisible();
  await expect(page.locator("#cap-daily")).toBeEnabled();
});

for (const [width, height] of [[375, 568], [390, 600]]) for (const colorScheme of ["light", "dark"] as const) {
  test(width + " " + colorScheme + " short screens keep routes, tabs and bottom controls reachable", async ({ page }) => {
    await page.emulateMedia({ colorScheme });
    const viewport = { width, height };
    await page.setViewportSize(viewport);
    const long = "sample/" + "fallback".repeat(12);
    await page.route("**/api/models", async route => {
      const data = await (await route.fetch()).json();
      data.roles.chat.fallbacks[0].model = long;
      await route.fulfill({ json: data });
    });
    for (const url of [system, spend, system + "/setup"]) {
      await page.goto(url);
      await expect(page.locator("html")).toHaveAttribute("data-theme", colorScheme);
      const surface = page.locator("[data-settings-surface]");
      await expect(surface.getByRole("button", { name: "More settings sections" })).toBeVisible();
      if (url === system) {
        await page.locator('[aria-controls="chat-details"]').click();
        const fallback = page.locator("#chat-details").getByText(long, { exact: true });
        await expect(fallback).toBeVisible();
        expect(await fallback.evaluate(el => el.scrollWidth <= el.clientWidth)).toBeTruthy();
        await expect(page.locator("#chat-details")).toContainText("Hosted");
      } else await expect(page.locator(url === spend ? "#cap-daily" : "#setup-required")).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      if (url === system) {
        await surface.getByRole("button", { name: "More settings sections" }).click();
        await page.getByRole("menuitem", { name: "Services" }).click();
        await page.getByRole("button", {name: /^Local studio/}).click();
        await expect(page.locator("#service-studio-title")).toBeVisible();
      }
      if (url.endsWith("setup")) await page.goto("/app/setup/models");
      const field = page.locator(url === spend ? "#cap-daily" : "input[type=password]").first();
      if (url === system && !(await field.isVisible())) {
        await field.locator('xpath=ancestor::*[@data-mobile-row]/button').click();
      }
      await field.focus();
      await page.setViewportSize({ width, height: height - 260 });
      await field.evaluate(el => el.scrollIntoView({ block: "center" }));
      await expect(field).toBeInViewport({ ratio: 1 });
      const last = surface.locator("button:visible:enabled, a:visible").last();
      await last.focus();
      await last.evaluate(el => el.scrollIntoView({ block: "center" }));
      await expect(last).toBeInViewport({ ratio: 1 });
      expect(await last.evaluate(el => el.getBoundingClientRect().bottom)).toBeLessThan(height - 280);
      await page.setViewportSize(viewport);
    }
  });
}


test("Classic routes keep the original controls", async ({ page }) => {
  await page.goto(system);
  await page.evaluate(() => localStorage.setItem("dom-look", "classic"));
  for (const [url, selector] of [[system, "#routing-title"], [spend, "#cap-daily"], [system + "/setup", "#setup-required"]]) {
    await page.goto(url);
    await expect(page.locator(selector)).toBeVisible();
    await expect(page.locator("[data-settings-surface]")).toHaveCount(0);
  }
});

test("Google connection leaves ungranted capabilities separate", async ({ page }) => {
  await page.route("**/api/integrations/google", async route => {
    const view = await (await route.fetch()).json();
    view.status = "connected";
    view.switches = [{ id: "gmail_read", label: "Read test mailbox", granted: false, on: false }];
    await route.fulfill({ json: view });
  });
  await page.goto(system + "?section=services");
  await page.getByText("Google access by capability").click();
  const row = page.getByRole("listitem").filter({ hasText: "Read test mailbox" }).filter({ has: page.locator("dl") });
  await expect(row.locator("div").filter({ hasText: "Connected" }).locator("dd")).toHaveText("Yes");
  await expect(row.locator("div").filter({ hasText: "Permitted" }).locator("dd")).toHaveText("No");
  await expect(page.locator("#google-gmail_read")).toBeDisabled();
});

test("the spend headline is the whole period and the breakdown names the day", async ({page}) => {
  await page.route("**/api/spend", async route => {
    const data: SpendView = await (await route.fetch()).json();
    data.daily.forEach((day, i) => Object.assign(day, {estimated:false, spent:i === 0 ? 0.41 : 0}));
    await route.fulfill({json:data});
  });
  await page.goto(spend);
  const chart = page.locator('[aria-labelledby="spend-chart-title"]');
  const amount = chart.getByText("$0.41",{exact:true}).first();
  await expect(amount).toBeVisible();
  await expect(chart.getByRole("heading", {level:3})).toContainText("$0.00");
  await chart.getByRole("group",{name:"Daily spend"}).getByRole("button").first().click();
  await expect(chart.getByRole("heading", {level:3})).toContainText("$0.41");
  await expect(amount).toBeVisible();
});

test("Permissions can jump straight to actions without changing a policy", async ({page}) => {
  await page.goto(system + "?section=permissions");
  const jump = page.getByLabel("Jump to permission section");
  await jump.selectOption("actions-google");
  await expect(page.locator('section[aria-labelledby="actions-google"]')).toBeFocused();
  await expect(page.locator("#actions-google")).toBeInViewport();
  await expect(jump).toHaveValue("");
});

for (const move of [false, true]) {
  test("a permissions jump with a late Media panel " + (move ? "respects manual scrolling" : "keeps its heading in view"), async ({ page, isMobile }) => {
    let release!: () => void;
    const delay = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/api/studio/limits", async route => {
      await delay;
      await route.continue();
    });
    const heading = page.locator("#actions-google");
    try {
      await page.goto(system + "?section=permissions");
      await expect(page.getByRole("form", { name: "Check a new model" })).toBeAttached();
      await page.evaluate(() => document.fonts.ready);
      await page.getByLabel("Jump to permission section").selectOption("actions-google");
      await expect(heading).toBeInViewport();
      if (move) {
        // Mobile WebKit has no wheel. Touch the page, then scroll back to the section picker.
        if (isMobile) {
          await heading.tap();
          await page.getByLabel("Jump to permission section").evaluate(el => el.scrollIntoView({ block: "start" }));
        } else {
          await page.mouse.wheel(0, -1200);
        }
        await expect(heading).not.toBeInViewport();
      }
    } finally {
      release();
    }
    await expect(page.locator("[data-spontaneity]")).toBeAttached();
    if (move) await expect(heading).not.toBeInViewport();
    else await expect(heading).toBeInViewport();
  });
}

test("a permissions jump survives late web fonts", async ({ page }) => {
  let release!: () => void;
  const delay = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/*.woff2", async route => {
    await delay;
    await route.continue();
  });
  try {
    await page.goto(system + "?section=permissions", { waitUntil: "domcontentloaded" });
    await page.getByLabel("Jump to permission section").selectOption("actions-google");
    await expect(page.locator('section[aria-labelledby="actions-google"]')).toBeFocused();
  } finally {
    release();
  }
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator("#actions-google")).toBeInViewport();
});

test("phone settings fit closed rows, keep drafts and restore desktop cards on rotation", async ({ page }) => {
  await page.setViewportSize({width:375, height:667});
  for (const [section, label] of [["models","Voice notes"], ["providers","API keys"], ["permissions","Media limits"], ["services","Local studio"]]) {
    await page.goto(system + "?section=" + section);
    const buttons = page.locator("[data-mobile-row] > button");
    const toggle = buttons.filter({hasText:label}).first();
    await expect(toggle).toHaveAttribute("aria-expanded","false");
    expect(await buttons.evaluateAll(all => all.every(el => {
      const r = el.getBoundingClientRect();
      return r.height >= 44 && r.height <= 100 && r.left >= 0 && r.right <= innerWidth;
    }))).toBeTruthy();
    const body = page.locator('[id="' + await toggle.getAttribute("aria-controls") + '"]');
    await expect(body.locator("[data-slot=card]").first()).toBeHidden();
    await toggle.click();
    await expect(body.locator("[data-slot=card]").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
    if (section === "providers") {
      const field = body.locator("input[type=password]").first();
      await field.fill("unsaved-example");
      await toggle.click();
      await expect(field).toBeHidden();
      await page.setViewportSize({width:1280, height:800});
      await expect(toggle).toBeHidden();
      await expect(field).toBeVisible();
      await expect(field).toHaveValue("unsaved-example");
      await page.setViewportSize({width:375, height:667});
      await toggle.click();
      await expect(field).toHaveValue("unsaved-example");
    }
  }
});

test("Studio and provider lists stay compact across phone and tablet rotation", async ({ page }) => {
  for (const [section, id] of [["models", "studio-title"], ["providers", "providers-chat"]]) {
    await page.goto(system + "?section=" + section);
    const group = page.locator(`section[aria-labelledby="${id}"]`);
    const toggles = group.locator("[data-mobile-row] > button");
    for (const width of [390, 768, 844, 1024, 1194]) {
      await page.setViewportSize({ width, height: 800 });
      await expect(toggles.first()).toBeVisible();
      await expect(group.locator("[data-slot=card]:visible")).toHaveCount(0);
      const positions = await toggles.evaluateAll(all => all.map(el => el.getBoundingClientRect()));
      for (const [i, rect] of positions.entries()) {
        expect(rect.height).toBeLessThanOrEqual(100);
        if (i) expect(Math.abs(rect.top - positions[i-1].bottom)).toBeLessThan(2);
      }
    }
    await toggles.first().click();
    await expect(group.locator("[data-slot=card]:visible")).toHaveCount(1);
  }
});
