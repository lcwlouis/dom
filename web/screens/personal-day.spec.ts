import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
import { watch } from "./preview";
import type { DaySource, FeedItem, PersonalDay, SourceKey } from "../src/lib/api";

const zone = "Asia/Singapore";
const now = "2027-01-16T09:15:00+08:00";
const today = (time: string) => "2027-01-16T" + time + ":00+08:00";
const labels = { travel: "Travel (Gmail)", tasks: "Google Tasks", calendars: "Shared calendars", github: "GitHub",
  home_assistant: "Home Assistant", proxmox: "Proxmox" };

function sample(key: SourceKey, overrides: Partial<FeedItem> = {}): FeedItem {
  return { id: key, title: key, at: null, end: null, all_day: false, href: "", state: "normal", detail: "", ...overrides };
}

const day: PersonalDay = {
  zone, weather: "Weather in Singapore now: 28°C, light rain. Today 26-31°C, 60% chance of rain.", attention: [],
  handoffs: [
    { id: "q1", title: "Review a message to the crew", href: "/app/waiting?proposal=p01" },
    { id: "q2", title: "Choose the train seats", href: "/app/work?task=t02" },
  ],
  items: [
    { id: "r1", title: "Dentist reminder", href: "/app/work/reminders?id=r01", kind: "reminder", at: today("10:00"),
      state: "upcoming", all_day: false, event_key: "dentist" },
    { id: "r2", title: "Pick up the passports", href: "/app/work/reminders?id=r02", kind: "reminder", at: today("12:40"),
      state: "upcoming", all_day: false },
    { id: "r3", title: "Pack the day bag", href: "/app/work/reminders?id=r03", kind: "reminder", at: "2027-01-16T17:00:00Z",
      state: "upcoming", all_day: false },
  ],
};
const visit = { text: "Dentist", at: today("10:30"), end: today("11:00"), all_day: false, kind: "calendar",
  event_key: "dentist", occurrence_key: "invitation" };
const content: Record<SourceKey, FeedItem[]> = {
  travel: [sample("travel", { title: "Island cruise check-in", detail: "Check-in closes", at: today("16:00"),
    href: "https://mail.google.com/mail/#all/abc" })],
  tasks: [sample("tasks", { title: "Book airport pickup", detail: "No due date · Trip", href: "https://tasks.google.com/" })],
  calendars: [sample("calendars", { ...visit, title: "Duplicate appointment", detail: "Family" }),
    sample("calendars", { id: "other", title: "Dinner at the marina", detail: "Family", at: today("19:30"), end: today("21:00") })],
  github: [sample("github", { title: "Add a trip overview", detail: "Review requested · sample/diary#18",
    state: "attention", href: "https://github.com/sample/diary/pull/18" })],
  home_assistant: [sample("home_assistant", { title: "Living room", detail: "25°C", at: today("09:10") })],
  proxmox: [sample("proxmox", { title: "All systems online", detail: "3 of 3 nodes" })],
};

async function setup(page: Page, look = "new", enabled = Object.keys(labels) as SourceKey[], { laterOnly = false, freeze = false } = {}) {
  const problems = await watch(page);
  await page.addInitScript(value => localStorage.setItem("dom-look", value), look);
  if (freeze) {
    // LocalClock counts elapsed seconds with performance.now(). Freeze both clocks for the screenshot.
    await page.clock.install({ time: new Date(Date.parse(now) - 60_000) });
    await page.clock.pauseAt(new Date(now));
  } else {
    await page.clock.setFixedTime(new Date(now));
  }
  const response = await page.request.get("/api/home", { headers: { "Sec-Fetch-Site": "same-origin" } });
  expect(response.ok()).toBeTruthy();
  const data = await response.json();
  await response.dispose();
  await page.route("**/api/shell", async route => {
    const original = await route.fetch();
    const shell = await original.json();
    await route.fulfill({ response: original, json: { ...shell, waiting: 2, queue: { ...shell.queue, count: 2, decisions: 2 } } });
  });
  await page.route("**/api/home", route => route.fulfill({ json: {
    ...data, now: { ...data.now, iso: now, clock: "09:15", greeting: "Good morning", date: "Saturday, 16 January" },
    today: { ...data.today, overdue: 0, next_reminder: laterOnly ? { when: "Next Wednesday", text: "Return the library books" }
      : { when: "Today 10:00", text: "Dentist reminder" } }, waiting: { ...data.waiting, count: 2, decisions: 2, automatic_sends: 0 },
    day: laterOnly ? { ...day, items: [] } : day, surfacing: [...data.surfacing.filter((p: {id: string}) => p.id !== "coming"), { id: "coming", rows: [] }],
  } }));
  await page.route("**/api/home/calendar*", route => route.fulfill({ json: { status: "ok", reason: "", events: [visit], timezone: zone } }));
  const sources: DaySource[] = (Object.keys(labels) as SourceKey[]).map(key => ({
    key, label: labels[key], detail: "", revision: "a".repeat(32), configured: true, enabled: enabled.includes(key),
  }));
  const reads: string[] = [];
  const writes: {source: SourceKey; enabled: boolean; revision: string}[] = [];
  await page.route("**/api/today/sources", route => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      writes.push(body);
      const entry = sources.find(s => s.key === body.source)!;
      if (entry.revision !== body.revision) return route.fulfill({ status: 409, json: { detail: "Changed" } });
      entry.enabled = body.enabled;
      entry.revision = "b".repeat(32);
    }
    return route.fulfill({ json: { sources } });
  });
  await page.route("**/api/today/feed?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const key = params.get("source") as SourceKey;
    reads.push(key);
    const entry = sources.find(s => s.key === key)!;
    if (!entry.enabled || entry.revision !== params.get("revision")) return route.fulfill({ status: 409, json: {} });
    return route.fulfill({ json: { status: "ok", detail: "", items: content[key] } });
  });
  return { sources, reads, writes, problems };
}

for (const [name, width, height, theme] of [["phone", 390, 844, "light"], ["desktop", 1280, 900, "light"],
  ["compact", 320, 568, "dark"]] as const) {
  test("personal day · " + name, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.emulateMedia({ colorScheme: theme, reducedMotion: "reduce" });
    const { reads, problems } = await setup(page, "new", undefined, { freeze: true });
    await page.goto("/app/today");
    const overview = page.getByRole("region", { name: "Your day" });
    await expect(overview.getByText("Dinner at the marina")).toBeVisible();
    await expect(overview.getByText("Dentist", { exact: true })).toHaveCount(1);
    await expect(overview.getByText("Duplicate appointment")).toHaveCount(0);
    await expect(overview.getByRole("link", { name: /Dentist/ })).toHaveAttribute("href", "/app/work/reminders?id=r01");
    await expect(overview.getByText(/Reminder 10:00/)).toBeVisible();
    await expect(overview.getByRole("link", { name: /Island cruise/ })).toHaveAttribute("rel", "noopener noreferrer");
    await expect(overview.getByText("Proxmox", { exact: true })).toBeVisible();
    await expect(overview.getByRole("status")).toHaveCount(0);
    expect(reads.sort()).toEqual(Object.keys(labels).sort());
    await page.evaluate(() => document.fonts.ready);
    if (name !== "compact") await expect(page).toHaveScreenshot("personal-day-" + name + ".png", {
      animations: "disabled",
    });
    await page.clock.resume(); // axe and the interactions below depend on browser timers.
    const check = async () => {
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      const audit = await new AxeBuilder({ page }).include('[aria-label="Your day"]').withTags(["wcag2a","wcag2aa","wcag21aa"]).analyze();
      expect(audit.violations.map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    };
    await check();
    await overview.getByRole("button", { name: "Tomorrow" }).click();
    await expect(overview.getByText("Pack the day bag")).toBeVisible();
    await expect(overview.getByText("01:00")).toBeVisible();
    await expect(overview.getByText("Pick up the passports")).toHaveCount(0);
    await overview.getByText("GitHub", { exact: true }).click();
    await expect(overview.getByRole("link", { name: /Add a trip overview/ })).toHaveAttribute("href", content.github[0].href);
    await overview.getByRole("button", { name: /Connections/ }).click();
    await expect(overview.getByRole("button", { name: "Hide Home Assistant" })).toBeVisible();
    await check();
    expect(problems).toEqual([]);
  });
}

test("Classic also uses the owner day, with no duplicate Coming up pane", async ({ page }) => {
  await setup(page, "classic", []);
  await page.goto("/app/today");
  await expect(page.getByRole("region", { name: "Your day" })).toBeVisible();
  await expect(page.getByText("Dentist", { exact: true })).toBeVisible();
  await expect(page.getByRole("tab", { name: "Coming up" })).toHaveCount(0);
  await expect(page.locator("#waiting-title")).toHaveCount(1);
});

for (const look of ["classic", "new"]) {
  test("a later reminder survives a clear two-day agenda in " + look, async ({ page }) => {
    await setup(page, look, [], { laterOnly: true });
    await page.goto("/app/today");
    await expect(page.getByText("Return the library books", { exact: false })).toBeVisible();
    await expect(page.getByText("Next Wednesday", { exact: true })).toHaveCount(1);
  });
}

test("only enabled feeds load and a second tab cannot silently re-enable one", async ({ page }) => {
  const { sources, reads, writes } = await setup(page, "new", []);
  await page.goto("/app/today");
  await page.getByRole("button", { name: /Connections/ }).click();
  const show = page.getByRole("button", { name: "Show Travel (Gmail)" });
  await expect(show).toBeVisible();
  expect(reads).toEqual([]);
  await show.click();
  await expect(page.getByText("Island cruise check-in")).toBeVisible();
  expect(reads).toEqual(["travel"]);
  expect(writes).toEqual([{ source: "travel", revision: "a".repeat(32), enabled: true }]);
  await page.getByRole("button", { name: "Hide Travel (Gmail)" }).click();
  await expect(show).toBeVisible();
  await expect(page.getByText("Island cruise check-in")).toHaveCount(0);
  sources[0].revision = "c".repeat(32);
  await show.click();
  await expect(page.getByText(/Your connections changed/)).toBeVisible();
  await expect(show).toBeEnabled();
  expect(writes.length).toBe(3);
  expect(reads).toEqual(["travel"]);
});

test("a slow service never blocks local work, a revocation drops its late answer", async ({ page }) => {
  const { sources } = await setup(page, "new", ["travel", "tasks"]);
  const waiting = Promise.withResolvers<void>();
  const began = Promise.withResolvers<void>();
  await page.route("**/api/today/feed?source=travel&*", async route => {
    began.resolve();
    await waiting.promise;
    await route.fulfill({ json: { status: "ok", detail: "", items: content.travel } });
  });
  try {
    await page.goto("/app/today");
    await began.promise;
    await expect(page.getByText("Pick up the passports")).toBeVisible();
    await expect(page.getByText("Google Tasks", { exact: true })).toBeVisible();
    sources[0].enabled = false;
    sources[0].revision = "b".repeat(32);
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(page.getByText(/Checking Travel/)).toHaveCount(0);
  } finally { waiting.resolve(); }
  await page.unrouteAll({ behavior: "wait" });
  await expect(page.getByText("Island cruise check-in")).toHaveCount(0);
});

test("a stale read reconciles once and never offers data rejected by the server", async ({ page }) => {
  await setup(page, "new", ["travel"]);
  let calls = 0;
  await page.route("**/api/today/feed?*", route => {
    calls++;
    return route.fulfill({ status: 409, json: { detail: "Changed" } });
  });
  await page.goto("/app/today");
  await expect(page.getByText("Couldn't refresh this connection.", { exact: false })).toBeVisible();
  expect(calls).toBe(2);
  await expect(page.getByText("Island cruise check-in")).toHaveCount(0);
  await expect(page.getByText("Pick up the passports")).toBeVisible();
});
