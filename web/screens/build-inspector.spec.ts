import { expect, test, type Page } from "@playwright/test";
import type { DeskData } from "../src/lib/api";

const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const lookOn = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));

function buildDeskFixture(opts: { empty?: boolean; finished?: boolean; steps?: number } = {}): DeskData {
  const empty = opts.empty ?? false;
  const finished = opts.finished ?? false;
  const steps = opts.steps ?? (finished ? 18 : 14);
  const observations = empty
    ? []
    : [
        {
          attempt: 1,
          seq: 2,
          kind: "accept",
          phase: "group_sync",
          outcome: "changed" as const,
          artifact_kind: "window_a",
          reason: null,
          at: "2026-11-22T20:29:45+00:00",
          action_label: "Testing group sync",
          outcome_label: "Window A changed",
          summary: "Testing group sync · Window A changed",
          reason_label: null,
        },
        {
          attempt: 1,
          seq: 1,
          kind: "run_check",
          phase: "unit_tests",
          outcome: "failed" as const,
          artifact_kind: "tests",
          reason: "tests",
          at: "2026-11-22T20:29:10+00:00",
          action_label: "Running project tests",
          outcome_label: "Tests failed",
          summary: "Running project tests · Tests failed",
          reason_label: "Project tests failed",
        },
      ];
  const inspect = empty
    ? {
        attempt: 1,
        active_attempt: 1,
        is_active_attempt: true,
        headline: "No activity reported yet",
        summary: "No activity reported yet.",
        last_action: null,
        last_outcome: null,
        last_result: null,
        last_at: null,
        age_seconds: null,
        age_label: null,
        observations: [],
      }
    : {
        attempt: 1,
        active_attempt: 1,
        is_active_attempt: true,
        revisions: [
          { number: 1, attempt: 1, at: PREVIEW_NOW.toISOString(), state: "applied to brief", delta: "Use indigo." },
          { number: 2, attempt: 2, at: PREVIEW_NOW.toISOString(), state: "queued", delta: "Other attempt." },
        ],
        headline: "Testing group sync · Window A changed",
        summary: "Testing group sync: window a changed.",
        last_action: "Testing group sync",
        last_outcome: "changed" as const,
        last_result: "Window A changed",
        last_at: "2026-11-22T20:29:45+00:00",
        age_seconds: 15,
        age_label: "15s ago",
        observations,
      };

  return {
    linked: finished ? "d000000000000042" : null,
    enabled: true,
    status: "stopped",
    container: "default",
    on_this_machine: true,
    error: null,
    handoff_host: null,
    viewer: "",
    containers: [
      {
        name: "default",
        host: "local",
        status: "stopped",
        state: finished ? "Stopped" : "Running",
        tone: finished ? "off" : "running",
        detail: "Build group tally plugin",
        selected: true,
        task: finished ? null : { id: "d000000000000042", status: "running", attempt: 1, brief: "Build group tally plugin" },
      },
    ],
    hosts: [{ name: "local", running: 0, max_containers: 1, memory_floor: "" }],
    task: finished
      ? null
      : {
          id: "d000000000000042",
          status: "running",
          attempt: 1,
          steps,
          steps_budget: 50,
          extra_steps: 15,
          auto_extra_steps: 15,
          total_steps_budget: 65,
          brief: "Build group tally plugin",
          error: null,
          created_at: "2026-11-22T20:25:00+00:00",
          project: "owner/plugin-tally",
          is_build: true,
          headless: true,
          inspect,
        },
    history: finished
      ? [
          {
            id: "d000000000000042",
            status: "done",
            container: "default",
            steps,
            attempt: 1,
            project: "owner/plugin-tally",
            is_build: true,
            receipt_lines: ["Tests: pass", "Plugin: tally, checks passed"],
            inspect,
            steps_budget: 50,
            extra_steps: 15,
            auto_extra_steps: 15,
            total_steps_budget: 65,
            brief: "Build group tally plugin",
            result: "Built the shared tally plugin.",
            error: "",
            finished: "Sun 22 Nov 20:30",
            created_at: "2026-11-22T20:25:00+00:00",
            finished_at: "2026-11-22T20:30:00+00:00",
          },
        ]
      : [],
  };
}

for (const [device, width] of [
  ["phone", 390],
  ["desktop", 1280],
] as const) {
  test.describe(`build inspector (${device})`, () => {
    test.use({ viewport: { width, height: 900 } });

    test("opens Inspect from compact active row, keeps failed checks visible, and handles disconnect", async ({ page }) => {
      await lookOn(page);
      await page.clock.install({ time: PREVIEW_NOW });
      let failNext = false;
      let emptyMode = true;
      await page.route("**/api/work/desk*", async (route) => {
        if (failNext) {
          return route.fulfill({ status: 500, json: { detail: "Offline" } });
        }
        return route.fulfill({ json: buildDeskFixture({ empty: emptyMode }) });
      });

      await page.goto("/app/work");
      const row = page.locator("[data-active-build-row]");
      await expect(row).toContainText("No activity reported yet");
      await expect(row).toContainText("14 of 65 steps");

      emptyMode = false;
      await page.clock.runFor(4500);
      await expect(row).toContainText("Testing group sync · Window A changed");

      await row.getByRole("button", { name: "Inspect" }).click();
      const inspector = device === "phone"
        ? page.getByRole("dialog")
        : page.getByRole("complementary", { name: /Build inspector/ });
      await expect(inspector).toBeVisible();
      await expect(inspector).toContainText("Build group tally plugin");
      await expect(inspector).toContainText("Headless");
      await expect(inspector).toContainText("Budget: 14 of 65 steps");
      await expect(inspector).toContainText("Testing group sync");
      await expect(inspector).toContainText("Running project tests");
      await expect(inspector).toContainText("Project tests failed");
      await expect(inspector.locator("iframe")).toHaveCount(0);

      // No horizontal overflow on phone or desktop.
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow).toBeLessThanOrEqual(0);

      // Disconnected refresh keeps dated safe observations.
      failNext = true;
      await page.clock.runFor(4500);
      await expect(inspector).toContainText("Disconnected");
      await expect(inspector).toContainText("Testing group sync");

      // Closing Inspect never cancels the task.
      const closeBtn = inspector.getByRole("button", { name: /Close/ });
      await closeBtn.click();
      await expect(inspector).toBeHidden();
      await expect(row).toBeVisible();
    });
  });
}

for (const pending of [false, true]) {
  test(`eight revisions fit the short phone with ${pending ? "a pending change" : "all changes applied"}`, async ({ page }) => {
    await lookOn(page);
    await page.setViewportSize({ width: 375, height: 568 });
    await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
    await page.clock.install({ time: PREVIEW_NOW });
    const data = buildDeskFixture();
    const inspect = data.task!.inspect!;
    inspect.revisions = Array.from({ length: 8 }, (_, index) => ({
      number: index + 1,
      attempt: 1,
      at: PREVIEW_NOW.toISOString(),
      state: pending && index === 7 ? "queued" : "applied to brief",
      delta: `Checklist item ${index + 1}. Keep the original labels, and group related entries under their own heading.`,
    }));
    await page.route("**/api/work/desk*", (route) => route.fulfill({ json: data }));
    await page.goto(`/app/work?task=${data.task!.id}&attempt=1`);

    const panel = page.getByRole("dialog");
    const evidence = panel.getByText(inspect.summary, { exact: true });
    const age = panel.getByText(/15s ago/).first();
    const tabs = panel.getByRole("tablist");
    await expect(evidence).toBeVisible();
    const evidenceBox = (await evidence.boundingBox())!;
    const ageBox = (await age.boundingBox())!;
    const tabsBox = (await tabs.boundingBox())!;
    const bottom = ({ y, height }: { y: number; height: number }) => Math.round(y + height);
    console.log(`375×568: evidence y=${Math.round(evidenceBox.y)}–${bottom(evidenceBox)}, age ends at ${bottom(ageBox)}, tabs y=${Math.round(tabsBox.y)}–${bottom(tabsBox)}`);
    expect(evidenceBox.y).toBeGreaterThanOrEqual(0);
    expect(bottom(ageBox)).toBeLessThanOrEqual(tabsBox.y);
    expect(bottom(tabsBox)).toBeLessThanOrEqual(568);
    await expect(panel.getByText("Build group tally plugin", { exact: true })).toHaveCount(1);
    await expect(panel.getByText("Running", { exact: true })).toHaveCount(1);
    await expect(panel.getByText("Attempt 1", { exact: true })).toHaveCount(1);
    if (pending) await expect(panel.getByText(inspect.revisions[7].delta, { exact: true })).toBeVisible();

    const firstChange = panel.getByText(inspect.revisions[0].delta, { exact: true });
    await expect(firstChange).toBeHidden();
    await panel.getByText(pending ? "7 changes" : "8 changes", { exact: true }).click();
    await expect(firstChange).toBeVisible();
  });
}

test.describe("build inspector deep links, tab persistence, Waiting, and session expiry", () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test("Waiting links to exact active attempt, keeps selected tab on refresh, and session expiry clears private text", async ({ page }) => {
    await lookOn(page);
    await page.clock.install({ time: PREVIEW_NOW });
    let finished = false;
    await page.route("**/api/waiting*", async (route) => {
      const real = await route.fetch();
      const base = await real.json();
      await route.fulfill({
        json: {
          ...base,
          active_builds: [
            {
              id: "d000000000000042",
              attempt: 1,
              status: "running",
              brief: "Build group tally plugin",
              project: "owner/plugin-tally",
              container: "default",
              headline: "Testing group sync · Window A changed",
              last_at: "2026-11-22T20:29:45+00:00",
            },
          ],
        },
      });
    });
    await page.route("**/api/work/desk*", (route) => route.fulfill({ json: buildDeskFixture({ finished }) }));

    await page.goto("/app/waiting");
    const buildLink = page.getByRole("link", { name: /Build group tally plugin/ });
    await expect(buildLink).toHaveAttribute("href", "/app/work?task=d000000000000042&attempt=1");
    await buildLink.click();

    await expect(page).toHaveURL(/\/app\/work\?task=d000000000000042&attempt=1$/);
    const panel = page.getByRole("complementary", { name: /Build inspector/ });
    await expect(panel).toBeVisible();
    await panel.getByText("1 change", { exact: true }).click();
    await expect(panel.getByText(/Revision 1 · applied to brief/)).toBeVisible();
    await expect(panel.getByText("Use indigo.")).toBeVisible();
    await expect(panel.getByText("Other attempt.")).toHaveCount(0);

    // Transition to finished and verify Receipt tab stays selected across a later refresh.
    finished = true;
    await page.clock.runFor(4500);
    const receiptTab = panel.getByRole("tab", { name: "Receipt" });
    await receiptTab.click();
    await expect(receiptTab).toHaveAttribute("aria-selected", "true");
    await page.clock.runFor(4500);
    await expect(receiptTab).toHaveAttribute("aria-selected", "true");
    await expect(panel).toContainText("Plugin: tally, checks passed");
    expect(await panel.innerText()).not.toContain("Built the shared tally plugin.");

    // Session expiry hides all private build content immediately.
    await page.route("**/api/shell", (route) =>
      route.fulfill({ status: 403, contentType: "text/plain", headers: { "X-Dom-Session": "expired" }, body: "Forbidden" }),
    );
    await page.clock.fastForward(10_500);
    await expect(page.getByRole("alert")).toContainText("Dashboard access expired");
    expect(await page.locator("body").innerText()).not.toContain("Build group tally plugin");
    expect(await page.locator("body").innerText()).not.toContain("Plugin: tally, checks passed");
  });
});

test.describe("build inspector history receipt fetch and query priority", () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test("opening Inspect on a history item without telemetry loads ?task=...&attempt=... even with another linked item", async ({ page }) => {
    await lookOn(page);
    await page.clock.install({ time: PREVIEW_NOW });
    const askedQueries: string[] = [];
    await page.route("**/api/work/desk*", (route) => {
      const url = new URL(route.request().url());
      askedQueries.push(url.search);
      const base = buildDeskFixture({ finished: true });
      const secondHistory = {
        ...base.history[0],
        id: "d000000000000099",
        attempt: 2,
        brief: "Second finished build",
        inspect: url.searchParams.get("task") === "d000000000000099" ? { ...base.history[0].inspect!, attempt: 2 } : undefined,
      };
      const firstHistory = { ...base.history[0], inspect: undefined };
      return route.fulfill({ json: { ...base, history: [firstHistory, secondHistory] } });
    });

    await page.goto("/app/work?task=d000000000000042&attempt=1");
    await page.getByRole("button", { name: /Second finished build/ }).click();
    await page.getByRole("button", { name: "Inspect build" }).click();

    await expect.poll(() => askedQueries.some((q) => q.includes("task=d000000000000099") && q.includes("attempt=2"))).toBe(true);
    const panel = page.getByRole("complementary", { name: /Build inspector/ });
    await expect(panel).toContainText("Attempt 2");
  });
});

for (const [width, height, colorScheme] of [
  [375, 568, "light"], [390, 600, "dark"], [820, 1024, "dark"],
  [1280, 800, "light"], [1280, 800, "dark"],
] as const) {
  test(`inspect evidence ${width} ${colorScheme}`, async ({ page }) => {
    await lookOn(page);
    await page.setViewportSize({ width, height });
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    await page.clock.install({ time: PREVIEW_NOW });
    let disconnected = false;
    const wide = width >= 1024;
    const id = "d000000000000042";
    await page.route("**/api/work/desk*", async (route) => {
      if (disconnected) return route.fulfill({ status: 500, json: { detail: "Offline" } });
      const params = new URL(route.request().url()).searchParams;
      const data = buildDeskFixture();
      const task = data.task!;
      const inspect = task.inspect!;
      task.attempt = 2;
      task.headless = !wide;
      const [latest, failure] = inspect.observations;
      Object.assign(inspect, {
        attempt: 2, active_attempt: 2, observations: [{ ...latest, attempt: 2 }],
        prior_failures: [failure], changes: [{ name: "Tests", state: "Passed" }],
      });
      if (wide && params.get("screen") === "true" && params.get("task") === id && params.get("attempt") === "2") {
        Object.assign(data, { screen: {
          taskId: id, attempt: 2, host: "example.org", at: latest.at,
          png: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        } });
      }
      await route.fulfill({ json: data });
    });
    await page.goto(`/app/work?task=${id}&attempt=2`);
    const panel = wide ? page.getByRole("complementary", { name: /Build inspector/ }) : page.getByRole("dialog");
    await expect(panel).toContainText("Attempt 2");
    await expect(panel).toContainText("Earlier failure · Attempt 1");
    await expect(panel).toContainText("Project tests failed");
    const activity = panel.getByRole("tab", { name: "Activity" });
    const screen = panel.getByRole("tab", { name: "Screen" });
    const changes = panel.getByRole("tab", { name: "Changes" });
    if (wide) await activity.press("ArrowRight");
    else await screen.click();
    await expect(screen).toHaveAttribute("aria-selected", "true");
    await expect(panel.locator("iframe")).toHaveCount(0);
    if (wide) {
      await expect(screen).toBeFocused();
      await expect(panel.getByRole("img")).toBeVisible();
      await expect(panel.locator("canvas")).toHaveAttribute("width", "1");
      await expect(panel).toContainText("example.org");
      await screen.press("ArrowRight");
    } else {
      await expect(panel).toContainText("runs without a screen");
      await changes.click();
    }
    await expect(panel.getByRole("tabpanel")).toContainText("Passed");
    await page.clock.runFor(4500);
    await expect(changes).toHaveAttribute("aria-selected", "true");
    expect(await panel.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    await screen.click();
    if (wide) await expect(panel.getByRole("img")).toBeVisible();
    disconnected = true;
    await page.clock.runFor(4500);
    await expect(panel).toContainText("Disconnected");
    await expect(panel.getByRole("img")).toHaveCount(0);
  });
}

test("a fresh phone opens Inspect and can switch attempts without mixing activity", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 568 });
  await page.clock.install({ time: PREVIEW_NOW });
  const data = buildDeskFixture();
  const task = data.task!;
  const first = task.inspect!;
  const active = {
    ...first, attempt: 2, active_attempt: 2, observations: [], revisions: [],
    summary: "Project tests passed. Page validation failed 3 times.",
  };
  await page.route("**/api/work/desk*", (route) => route.fulfill({ json: {
    ...data, linked: task.id, task: { ...task, attempt: 2, inspect: active },
    focused_inspect: { ...first, active_attempt: 2, is_active_attempt: false },
  } }));
  await page.goto(`/app/work?task=${task.id}&attempt=1`);
  const panel = page.getByRole("dialog");
  await expect(panel.getByText(first.summary, { exact: true })).toBeVisible();
  await expect(panel.getByText(active.summary)).toHaveCount(0);
  await panel.getByRole("button", { name: "View current attempt 2" }).click();
  await expect(panel.getByText(active.summary)).toBeVisible();
  await expect(panel.getByText(first.summary, { exact: true })).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(`task=${task.id}&attempt=2$`));
});

test("a completed build opens its checks and revision before unrelated own work loads", async ({ page }) => {
  await lookOn(page);
  await page.setViewportSize({ width: 375, height: 568 });
  const data = buildDeskFixture({ finished: true });
  const row = data.history[0];
  row.inspect!.summary = "Outcome unconfirmed while finishing.";
  row.inspect!.last_outcome = "unknown";
  row.final_checks = ["Tests passed", "Acceptance passed", "List order verified"];
  await page.route("**/api/work/desk*", route => route.fulfill({ json: data }));
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/work/own*", async route => {
    await waiting;
    await route.fulfill({ json: { tasks: [] } });
  });
  try {
    await page.goto(`/app/work?task=${row.id}&attempt=1`);
    const panel = page.getByRole("dialog");
    await expect(panel.getByRole("tab", { name: "Receipt" })).toHaveAttribute("aria-selected", "true");
    await expect(panel.getByText("List order verified")).toBeInViewport();
    await expect(panel.getByText("Use indigo.")).toBeInViewport();
    await expect(panel.getByText("Other attempt.")).toHaveCount(0);
    await expect(panel.getByText(row.inspect!.summary)).toHaveCount(0);
    await expect(panel).toContainText("Plugin: tally, checks passed");
    await panel.getByRole("tab", { name: "Activity" }).click();
    await expect(panel.getByText(row.inspect!.summary)).toBeVisible();
  } finally {
    release();
  }
});

test("an unchanged screen reuses only the visible frame until it is revoked", async ({ page }) => {
  await lookOn(page);
  await page.clock.install({ time: PREVIEW_NOW });
  await page.setViewportSize({ width: 1280, height: 800 });
  const reads: (string | null)[] = [];
  const key = "b".repeat(32);
  const id = "d000000000000042";
  let revoked = false;
  await page.route("**/api/work/desk*", route => {
    const query = new URL(route.request().url()).searchParams;
    const data = buildDeskFixture();
    data.task!.headless = false;
    if (query.get("screen") === "true") {
      const seen = query.get("screen_key");
      reads.push(seen);
      if (!revoked) Object.assign(data, { screen: {
        taskId: id, attempt: 1, at: PREVIEW_NOW.toISOString(), host: "example.org", key,
        ...(seen === key ? { unchanged: true } : {
          png: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        }),
      } });
    }
    return route.fulfill({ json: data });
  });
  await page.goto("/app/work?task=" + id + "&attempt=1");
  const panel = page.getByRole("complementary", { name: /Build inspector/ });
  const screen = panel.getByRole("tab", { name: "Screen" });
  const picture = panel.getByRole("img");
  await screen.click();
  await expect(picture).toBeVisible();
  await page.clock.runFor(4100);
  await expect.poll(() => reads.length).toBeGreaterThan(1);
  expect(reads.slice(0, 2)).toEqual([null, key]);
  await expect(picture).toBeVisible();
  revoked = true;
  await page.clock.runFor(4100);
  await expect(picture).toHaveCount(0);
  revoked = false;
  await page.clock.runFor(4100);
  await expect(picture).toBeVisible();
  expect(reads.at(-1)).toBeNull();
  await panel.getByRole("tab", { name: "Activity" }).click();
  await screen.click();
  await expect(picture).toBeVisible();
  expect(reads.at(-1)).toBeNull();
});

for (const look of ["classic", "new"]) {
  test("slow Task reads stay single and skip skill scans in " + look, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
    await page.clock.install({ time: PREVIEW_NOW });
    const paths: string[] = [];
    let release!: () => void;
    const gate = new Promise<void>(done => { release = done; });
    await page.route(/\/api\/work\/(own|desk)(\?|$)/, async route => {
      const url = new URL(route.request().url());
      paths.push(url.pathname + url.search);
      await gate;
      return route.continue();
    });
    try {
      await page.goto("/app/work");
      await expect.poll(() => paths.length).toBeGreaterThanOrEqual(2);
      await page.clock.runFor(8500);
      expect(paths.sort()).toEqual(["/api/work/desk", "/api/work/own?skills=false"]);
    } finally { release(); }
    await expect(page.locator("#work-tasks")).toBeVisible();
    await page.clock.runFor(4200);
    await expect.poll(() => paths.length).toBeGreaterThan(2);
  });
}
