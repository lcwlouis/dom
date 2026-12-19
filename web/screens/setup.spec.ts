import { expect, test } from "@playwright/test";

// The setup wizard against the preview Dom, with the server's answers to the wizard's writes canned: nothing here
// saves a key anywhere. What matters is what the page does with a secret it is given.
test.use({ viewport: { width: 1280, height: 900 }, colorScheme: "dark" });

const FAKE_KEY = "sk-or-v1-" + "ab12".repeat(8);

test("a typed key goes to the server once, in a hidden box, and never comes back to the page", async ({ page }) => {
  const sent: string[] = [];
  await page.route("**/api/onboarding/apply", async (route) => {
    sent.push(route.request().postData() ?? "");
    await route.fulfill({
      json: { ok: true, changed: true, detail: "Saved the key.", restart_needed: true, test: { status: "ok", detail: "The key works.", checked: true, confirmation: "", bot: "", notices: [] } },
    });
  });
  await page.goto("/app/setup/models");
  await expect(page.getByRole("heading", { level: 1, name: "Set up" })).toBeVisible();
  const key = page.getByLabel(/key/i).first();
  await expect(key).toHaveAttribute("type", "password");
  await key.fill(FAKE_KEY);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByText("Saved the key.")).toBeVisible();
  expect(sent).toHaveLength(1);
  expect(sent[0]).toContain(FAKE_KEY);
  await expect(key).toHaveValue("");
  expect(await page.content()).not.toContain(FAKE_KEY);
});

test("a step the server refuses shows why, beside the form", async ({ page }) => {
  await page.route("**/api/onboarding/apply", async (route) => {
    await route.fulfill({ json: { ok: false, changed: false, detail: "That key was refused.", test: { status: "fail", detail: "That key was refused.", checked: true, confirmation: "", bot: "", notices: [] } } });
  });
  await page.goto("/app/setup/models");
  await page.getByLabel(/key/i).first().fill(FAKE_KEY);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("alert").getByText("That key was refused.")).toBeVisible();
});

test("the checklist groups the parts by how much they matter and never shows a key", async ({ page }) => {
  await page.goto("/app/system/setup");
  await expect(page.getByRole("heading", { level: 1, name: "Setup" })).toBeVisible();
  for (const name of ["Required", "Recommended", "Optional"]) await expect(page.getByRole("heading", { level: 2, name })).toBeVisible();
  await expect(page.getByText("Telegram", { exact: true }).first()).toBeVisible();
  expect(await page.content()).not.toMatch(/sk-or-v1-[A-Za-z0-9]{16}/);
});

test("the checklist shows the last self-test in one line, and what failed on tap", async ({ page }) => {
  await page.route(url => url.pathname === "/api/setup", async (route) => {
    const data = await (await route.fetch()).json();
    await route.fulfill({
      json: {
        ...data,
        selftest: {
          ok: false, note: "", line: "Self-test Sat 12 Dec 02:10: 1 of 19 checks failed.",
          results: [
            { status: "fail", name: "Picture descriptions", detail: "the media model answered 404" },
            { status: "skip", name: "Voice notes", detail: "no speech-to-text is set up" },
          ],
        },
      },
    });
  });
  await page.goto("/app/system/setup");
  const test = page.getByTestId("selftest");
  await expect(test.getByText("1 of 19 checks failed")).toBeVisible();
  await expect(page.getByText("Picture descriptions: the media model answered 404")).toBeHidden();
  await test.getByText("1 of 19 checks failed").click();
  await expect(page.getByText("Picture descriptions: the media model answered 404")).toBeVisible();
  await expect(page.getByText("Voice notes: no speech-to-text is set up")).toBeVisible();
  // Let the background checklist read finish before closing the intercepted route.
  await expect(page.getByRole("button", { name: "Check Plugins" })).toBeVisible();
});

test("set-up and optional parts are one line that opens on a tap; parts that need you stay open", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  // Whether Plugins can run depends on the machine (bubblewrap on Linux), so the test fixes it as needing attention.
  await page.route(url => url.pathname === "/api/setup", async (route) => {
    const data = await (await route.fetch()).json();
    for (const row of data.rows) {
      if (row.id !== "plugins") continue;
      row.status = "attention";
      row.detail ||= "Plugins that need internet are off because their network is not ready.";
      row.docs ||= "docs/guides/troubleshooting.md#plugin.sandbox";
    }
    await route.fulfill({ json: data });
  });
  await page.goto("/app/system/setup");
  const main = page.getByRole("main");
  // Time and place is set up: one line, its detail folded behind its name.
  const time = main.getByRole("button", { name: /^Time and place/ });
  await expect(time).toHaveAttribute("aria-expanded", "false");
  await expect(main.getByRole("link", { name: "Change Time and place" })).toBeVisible();
  // Telegram is required and not set up: open, with the command to run.
  await expect(main.getByText("dom setup <home> telegram")).toBeVisible();
  await expect(main.getByRole("button", { name: /^Telegram/ })).toHaveCount(0);
  // Plugins need attention: open, with What this means.
  await expect(main.getByRole("link", { name: "What this means for Plugins" })).toBeVisible();
  // Desktop is optional: its command opens with its name.
  const desktop = main.getByRole("button", { name: /^Desktop/ });
  await expect(main.getByText("sudo dom desktop-setup <home> --yes")).toBeHidden();
  await desktop.click();
  await expect(desktop).toHaveAttribute("aria-expanded", "true");
  await expect(main.getByText("sudo dom desktop-setup <home> --yes")).toBeVisible();
  // Check stays on the line, named for its part.
  await expect(main.getByRole("button", { name: "Check Persona" })).toBeVisible();
});

test("setup mode's page walks the steps, then Start shows the claim line", async ({ page }) => {
  // A required step with nothing saved has no Next: it is saved first (the server's answer canned).
  await page.route("**/api/onboarding/apply", async (route) => {
    await route.fulfill({ json: { ok: true, changed: true, detail: "", test: { status: "ok", detail: "", checked: true, confirmation: "", bot: "", notices: [] } } });
  });
  await page.route("**/api/onboarding/start", async (route) => {
    await route.fulfill({ status: 202, json: { handover: "local", bot: "demo_dom_bot", claimed: false, claim_line: "/claim abcdEFGH1234" } });
  });
  await page.goto("/app/onboarding");
  await expect(page.getByRole("heading", { level: 1, name: "Set up Dom" })).toBeVisible();
  // No menu around it: setup mode has nothing else to show.
  await expect(page.getByRole("navigation", { name: /main|primary/i })).toHaveCount(0);
  for (let step = 0; step < 12 && !(await page.getByRole("button", { name: "Start Dom" }).isVisible()); step++) {
    const advance = page.getByRole("button", { name: /^(Next|Skip for now|Review and start)$/ });
    if (!(await advance.count())) await page.getByRole("button", { name: "Save", exact: true }).click();
    await advance.first().click();
  }
  await page.getByRole("button", { name: "Start Dom" }).click();
  await expect(page.getByText("Dom is starting")).toBeVisible();
  await expect(page.getByText("/claim abcdEFGH1234")).toBeVisible();
  await expect(page.getByText("demo_dom_bot")).toBeVisible();
});

test("a starting job is filed as a card and says where to approve it", async ({ page }) => {
  const filed: string[] = [];
  await page.route("**/api/setup/jobs", async (route) => {
    await route.fulfill({
      json: {
        enabled: true,
        templates: [
          { id: "headlines", title: "Weekday headlines at 08:00", schedule: "Weekdays 08:00" },
          { id: "stretch", title: "A stretch nudge", schedule: "Weekdays 15:00" },
        ],
      },
    });
  });
  await page.route("**/api/setup/jobs/draft", async (route) => {
    filed.push(route.request().postData() ?? "");
    await route.fulfill({ json: { id: "p1", title: "Weekday headlines", href: "/app/waiting" } });
  });
  await page.goto("/app/setup/jobs");
  const first = page.getByRole("listitem").filter({ hasText: "Weekday headlines at 08:00" });
  await first.getByRole("button", { name: "Add as a card" }).click();
  await expect(first.getByText("Waiting for you")).toBeVisible();
  await expect(first.getByRole("link", { name: "Review it" })).toHaveAttribute("href", "/app/waiting");
  expect(filed).toEqual([JSON.stringify({ template: "headlines" })]);
});

for (const look of ["new", "classic"]) {
  test(`Setup stays usable during a slow plugin check and a failed read can retry (${look})`, async ({page}) => {
    await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
    let release!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    let attempts = 0;
    await page.route(url => url.pathname === "/api/setup", async route => {
      if (new URL(route.request().url()).searchParams.has("quick")) {
        const full = await (await route.fetch({url: new URL("/api/setup", route.request().url()).href})).json();
        full.rows = full.rows.filter((row: {id: string}) => row.id !== "plugins");
        await route.fulfill({json:{...full, plugins_pending:true}});
      } else if (++attempts === 1) {
        await held;
        await route.fulfill({status:503});
      } else await route.continue();
    });
    await page.goto("/app/system/setup");
    const basics = page.getByRole("button", {name:/^Time and place/});
    try {
      await expect(page.getByText("Checking Plugins…")).toBeVisible();
      await expect(page.getByRole("button", {name:"Check Plugins"})).toHaveCount(0);
      await basics.click();
      await expect(basics).toHaveAttribute("aria-expanded","true");
    } finally {
      release();
    }
    await page.getByRole("button", {name:"Retry plugin check"}).click();
    await expect(page.getByRole("button", {name:"Check Plugins"})).toBeVisible();
    await expect(basics).toHaveAttribute("aria-expanded","true");
    expect(attempts).toBe(2);
  });
}
