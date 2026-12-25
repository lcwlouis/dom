import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";

import { expect, test } from "./fetching";

const scope = '[data-look="new"]';
const agenda = "/app/work/reminders";
const paths = ["/app/today", "/app/work", agenda, "/app/work/jobs"];
const look = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));
const headers = { "Sec-Fetch-Site": "same-origin" };
const read = async (page: Page, path: string) => (await page.request.get(path, { headers })).json();

async function fit(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  const surface = page.locator(scope).first();
  expect(await surface.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
}

for (const colorScheme of ["light", "dark"] as const) {
  for (const [width, height] of [[375, 568], [390, 600]]) {
    test(`short phone ${width} ${colorScheme}`, async ({ page }) => {
      await look(page);
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      for (const path of paths) {
        await page.setViewportSize({ width, height });
        await page.goto(path);
        await expect(page.locator(scope).first()).toBeVisible();
        const ready = path === "/app/today" ? page.locator("#waiting-title") :
          path === agenda ? page.getByText("Water the plants", { exact: true }) :
          path === "/app/work" ? page.getByRole("button", { name: "I'm done, resume Dom" }) :
          page.getByRole("list", { name: "Scheduled jobs" });
        await expect(ready).toBeVisible();
        if (path === paths[0] || path === paths[1]) await expect(ready).toBeInViewport({ ratio: 1 });
        await fit(page);
        const small = await page.locator(scope).first().evaluate(el => [...el.querySelectorAll<HTMLElement>("button,a[href]")]
          .filter(node => node.offsetParent && (node.offsetHeight < 44 || node.offsetWidth < 44))
          .map(node => [node.getAttribute("aria-label") ?? node.textContent?.trim(), node.offsetWidth, node.offsetHeight]));
        expect.soft(small, path).toEqual([]);
        if (width === 375) {
          const axe = await new AxeBuilder({ page }).include(scope).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
          expect.soft(axe.violations.map(v => [v.id, v.nodes.map(n => n.target)]), path).toEqual([]);
        }
        const last = page.locator(scope).first().locator("button:visible,a[href]:visible").last();
        await last.evaluate(el => el.scrollIntoView({ block: "center" }));
        await expect(last).toBeInViewport({ ratio: 1 });
        expect((await last.boundingBox())!.y + (await last.boundingBox())!.height).toBeLessThan(height - 50);
        await page.setViewportSize({ width, height: height - 255 });
        if (path === agenda) {
          await page.getByRole("button", { name: "New reminder" }).click();
          const form = page.locator("form").filter({ hasText: "New reminder" });
          await form.getByLabel("Reminder", { exact: true }).fill("Sample plant");
          await form.getByLabel("Date", { exact: true }).fill("2027-01-04");
          await form.getByLabel("Time", { exact: true }).fill("09:00");
          await form.getByText("Different time zone").click();
          await form.getByLabel("Time zone", { exact: true }).fill("Europe/London");
          for (const field of await form.locator("input,textarea,select").all()) {
            await field.focus();
            await field.evaluate(el => el.scrollIntoView({ block: "center" }));
            await expect(field).toBeInViewport({ ratio: 1 });
          }
          await form.getByRole("button", { name: "Preview" }).click();
          await expect(form.getByText(/Next occurrence/)).toBeVisible();
          const save = form.getByRole("button", { name: "Save" });
          await save.scrollIntoViewIfNeeded();
          await expect(save).toBeInViewport({ ratio: 1 });
          await fit(page);
        } else if (path === paths[3]) {
          const row = ready.getByRole("button").first();
          await row.click();
          const dialog = page.getByRole("dialog");
          await expect(dialog.getByRole("button", { name: "Close" })).toBeInViewport();
          await dialog.getByRole("button", { name: /^Delete / }).click();
          const confirm = page.getByRole("alertdialog");
          await expect(confirm.getByRole("button", { name: "Keep it" })).toBeInViewport();
          await confirm.getByRole("button", { name: "Keep it" }).click();
          await dialog.getByRole("button", { name: "Close" }).click();
          await expect(row).toBeFocused();
        }
      }
    });
  }
}

test("Classic stays outside New look on all four routes", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));
  for (const path of paths) {
    await page.goto(path);
    await expect(page.locator("h1")).toBeVisible();
    await expect(page.locator(scope)).toHaveCount(0);
  }
});

test("cancelled handoff explains the current state and removes resume", async ({ page }) => {
  await look(page);
  const desk = await read(page, "/api/work/desk");
  await page.route("**/api/work/desk/done", route => route.fulfill({ json: {
    ...desk, ok: false, message: "The handoff has already ended.", task: null,
    history: [{ ...desk.task, status: "cancelled", result: "", finished_at: desk.task.created_at }, ...desk.history],
  }}));
  await page.goto("/app/work");
  const resume = page.getByRole("button", { name: "I'm done, resume Dom" });
  await resume.click();
  await expect(page.getByText(/Task is now: cancelled/)).toBeVisible();
  await expect(resume).toHaveCount(0);
});

test("stale job edits keep the original revision until Load latest", async ({ page }) => {
  await look(page);
  const data = await read(page, "/api/work/jobs");
  const job = data.jobs[0];
  const first = job.updated_at;
  const revisions: string[] = [];
  await page.route("**/api/work/jobs*", route => route.fulfill({ json: { ...data, enabled: true, linked: job.id } }));
  await page.route("**/api/work/jobs/update", route => {
    revisions.push(route.request().postDataJSON().expected);
    return route.fulfill({ status: 409, json: { detail: "Another edit arrived." } });
  });
  await page.goto("/app/work/jobs?id=" + job.id);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Edit " + job.title }).click();
  const title = dialog.getByLabel("Title", { exact: true });
  await title.fill("My draft");
  Object.assign(job, { title: "Other edit", updated_at: "second" });
  const save = dialog.getByRole("button", { name: "Save changes" });
  await save.click();
  await expect(dialog.getByRole("alert")).toHaveText("Another edit arrived.");
  await expect(title).toHaveValue("My draft");
  await save.click();
  await expect.poll(() => revisions.length).toBe(2);
  expect(revisions).toEqual([first, first]);
  await dialog.getByText("Load latest").click();
  await expect(title).toHaveValue("Other edit");
});

const zone = "Asia/Singapore";
const now = "2027-01-16T00:15:00+08:00";
const event = { text: "Sample meeting", kind: "calendar", at: "2027-01-16T00:10:00+08:00",
  end: "2027-01-16T01:00:00+08:00", when: "00:10", all_day: false };

test("calendar coverage stays visible alongside reminders and drops hidden titles", async ({ page }) => {
  await look(page);
  const list = await read(page, "/api/work/reminders");
  await page.route("**/api/work/reminders", route => route.fulfill({ json: { ...list, now, timezone: zone } }));
  for (const [status, reason] of [
    ["ok", ""], ["failed", "Couldn't read Google Calendar."], ["partial", "One calendar couldn't be read."],
    ["off", "Calendar Read is off."], ["disconnected", "Google Calendar is disconnected."],
  ]) {
    await page.route("**/api/home/calendar*", route => route.fulfill({ json: {
      status, reason, now, timezone: zone, events: status === "partial" ? [event] : [],
    }}));
    await page.goto(agenda);
    await expect(page.getByText("Water the plants", { exact: true })).toBeVisible();
    await expect(page.getByText(/Shows your main calendar and Dom's calendars/)).toBeVisible();
    await expect(page.getByText(reason || "No events today or tomorrow.")).toBeVisible();
    if (reason) await expect(page.getByText("No events today or tomorrow.")).toHaveCount(0);
    if (status === "partial") {
      await expect(page.getByText(event.text)).toBeVisible();
      await expect(page.getByText("Now · 16 Jan 2027, 00:10")).toBeVisible();
    } else await expect(page.getByText(event.text)).toHaveCount(0);
    if (status === "disconnected") await expect(page.getByText("Settings → Services")).toHaveAttribute("href", "/app/system?section=services");
  }
});

test("owner midnight in a UTC browser, old overdue reminders, all-day expiry and Today count", async ({ page }) => {
  await look(page);
  await page.clock.install();
  const list = await read(page, "/api/work/reminders");
  const reminders = ["2027-01-15T23:30:00+08:00", "2027-01-15T22:14:00+08:00", "2027-01-16T00:10:00+08:00"].map((due_at, i) =>
    ({ ...list.reminders[0], text: "Sample " + i, repeat: "", due_at, id: "r00000000000000" + i }));
  let clock = "2027-01-15T23:50:00+08:00";
  await page.route("**/api/work/reminders", route => route.fulfill({ json: { timezone: zone, now: clock, reminders } }));
  await page.route("**/api/home/calendar*", route => route.fulfill({ json: {
    status: "ok", timezone: zone, now: clock, reason: "", events: [{ ...event, all_day: true, when: "Today · all day",
      at: "2027-01-15T00:00:00+08:00", end: "2027-01-16T00:00:00+08:00" }],
  }}));
  await page.goto(agenda);
  await expect(page.getByText(/Tomorrow · 16 Jan/)).toBeVisible();
  await expect(page.getByText(event.text)).toBeVisible();
  clock = now;
  await page.clock.fastForward(25 * 60000);
  await expect(page.getByText(event.text)).toHaveCount(0);
  const late = page.getByRole("list", { name: "Overdue" });
  await expect(late).toContainText("15 Jan 2027, 23:30");
  await expect(late).toContainText("Sample 1");
  const home = await read(page, "/api/home");
  const overdue = reminders.filter(row => Date.parse(row.due_at) < Date.parse(clock)).length;
  await page.route("**/api/home", route => route.fulfill({ json: { ...home, today: { ...home.today, overdue } } }));
  await page.goto("/app/today");
  await expect(page.getByRole("link", { name: /3 overdue/ })).toHaveAttribute("href", agenda);
  await expect(page.locator("h1")).toHaveCount(1);
  await expect(page.getByRole("link", { name: /Continue in your DM/ })).toHaveAttribute("href", "/app");
});

async function openForm(page: Page) {
  await look(page);
  await page.goto(agenda);
  await page.getByRole("button", { name: "New reminder" }).click();
  const form = page.locator("form").filter({ hasText: "New reminder" });
  await form.getByLabel("Reminder", { exact: true }).fill("Water the sample plant");
  await form.getByLabel("Date", { exact: true }).fill("2027-01-04");
  await form.getByLabel("Time", { exact: true }).fill("09:00");
  return { form, preview: form.getByRole("button", { name: "Preview" }), save: form.getByRole("button", { name: "Save" }) };
}

test("preview is read-only, names the recurrence and clears on edit", async ({ page }) => {
  const list = await read(page, "/api/work/reminders");
  await page.route("**/api/work/reminders", route => route.fulfill({ json: { ...list, timezone: zone } }));
  await page.route("**/api/work/reminders/create", route => {
    const body = route.request().postDataJSON();
    expect(body).toMatchObject({ timezone: zone, repeat: "weekdays", time: "09:00", preview: true });
    return route.fulfill({ json: { ...body, day: "Mon 4 Jan 2027, 09:00", next: "2027-01-04T09:00:00+08:00", notes: [] } });
  });
  const { form, preview, save } = await openForm(page);
  await form.getByLabel("Repeat").selectOption("weekdays");
  const count = await page.locator('[id^="reminder-row-"]').count();
  await preview.click();
  await expect(form.getByRole("status")).toContainText("Mon 4 Jan 2027, 09:00");
  await expect(form.getByRole("status")).toContainText("Asia/Singapore · Every weekday");
  await expect(page.locator('[id^="reminder-row-"]')).toHaveCount(count);
  await expect(save).toBeEnabled();
  await form.getByLabel("Time", { exact: true }).fill("10:00");
  await expect(form.getByRole("status")).toHaveCount(0);
  await expect(save).toBeDisabled();
});

test("London clock changes and validation errors stay inline", async ({ page }) => {
  const { form, preview, save } = await openForm(page);
  await form.getByText("Different time zone").click();
  await form.getByLabel("Time zone", { exact: true }).fill("Europe/London");
  const date = form.getByLabel("Date", { exact: true });
  await date.fill("2027-10-31");
  await form.getByLabel("Time", { exact: true }).fill("01:30");
  await preview.click();
  await expect(form.getByText(/happens twice/)).toBeVisible();
  await date.fill("2027-03-28");
  await preview.click();
  await expect(form.getByRole("alert")).toContainText("doesn't exist");
  await expect(date).toHaveValue("2027-03-28");
  await expect(save).toBeDisabled();
  await date.fill("2020-01-01");
  await preview.click();
  await expect(form.getByRole("alert")).toContainText("already gone");
  await date.fill("2027-01-04");
  await preview.click();
  await page.route("**/api/work/reminders/create", route => route.fulfill({ status: 409, json: { detail: "at most 50 active reminders" } }));
  await save.click();
  await expect(form.getByRole("alert")).toContainText("at most 50 active reminders");
});

for (const edit of [false, true]) {
  test(`lost save reconciles safely with ${edit ? "an edited draft" : "the same key"}`, async ({ page }) => {
    await page.addInitScript(() => Object.defineProperty(crypto, "randomUUID", { value: undefined }));
    const keys: string[] = [];
    const created: boolean[] = [];
    const records = new Map<string, string>();
    const release = Promise.withResolvers<void>();
    let reads = 0;
    await page.route("**/api/work/reminders", route => { reads++; return route.continue(); });
    await page.route("**/api/work/reminders/create", async route => {
      const body = route.request().postDataJSON();
      if (body.preview) return route.continue();
      keys.push(body.key);
      const result = await route.fetch();
      const data = await result.json();
      created.push(data.created);
      records.set(data.reminder.id, data.reminder.created_at);
      if (keys.length === 1) {
        await release.promise;
        return route.abort();
      }
      return route.fulfill({ response: result });
    });
    try {
      const { form, preview, save } = await openForm(page);
      await preview.click();
      await save.dblclick();
      await expect(save).toBeDisabled();
      release.resolve();
      await expect(form.getByText(/No answer came back/)).toBeVisible();
      expect(keys).toHaveLength(1);
      expect(keys[0]).toMatch(/^[a-f0-9]{32}$/);
      if (edit) {
        const before = reads;
        await form.getByLabel("Reminder", { exact: true }).fill("Water the sample tree");
        await expect(form.getByText(/List refreshed/)).toBeVisible();
        expect(reads).toBeGreaterThan(before);
        await preview.click();
      }
      await save.click();
      await expect(form).toHaveCount(0);
      expect(keys[0] === keys[1]).toBe(!edit);
      expect(created).toEqual([true, edit]);
      expect(records.size).toBe(edit ? 2 : 1);
    } finally {
      release.resolve();
      for (const [id, expected] of records) {
        const result = await page.request.post("/api/work/reminders/delete", {
          headers: { ...headers, Origin: new URL(page.url()).origin }, data: { id, expected },
        });
        expect(result.ok()).toBeTruthy();
      }
    }
  });
}

test("Jobs keeps held text private until opened and refreshes refused pause", async ({ page }) => {
  await look(page);
  const data = await read(page, "/api/work/jobs");
  data.enabled = true;
  const job = data.jobs.find((row: { status: string }) => row.status === "active");
  const first = job.updated_at;
  await page.route("**/api/work/jobs", route => route.fulfill({ json: data }));
  const stamps: string[] = [];
  await page.route("**/api/work/jobs/pause", route => {
    stamps.push(route.request().postDataJSON().expected);
    if (stamps.length === 1) return route.fulfill({ status: 409, json: { detail: "Edited elsewhere." } });
    job.status = "paused";
    job.next_run = null;
    return route.fulfill({ json: { ...data, ok: true, message: "Job paused." } });
  });
  await page.goto("/app/work/jobs");
  const list = page.getByRole("list", { name: "Scheduled jobs" });
  await list.getByRole("button", { name: /Held/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText(/Tap the voucher/)).toHaveCount(0);
  await dialog.getByRole("button", { name: "Read held message" }).click();
  await expect(dialog.getByText(/Tap the voucher/)).toBeVisible();
  await page.keyboard.press("Escape");
  await list.getByRole("button", { name: new RegExp(job.title) }).click();
  await expect(dialog.getByText("Pausing stops future runs. Work already started may still incur costs.")).toBeVisible();
  Object.assign(job, { next_run: "Tomorrow 09:07", updated_at: "edited" });
  const pause = dialog.getByRole("button", { name: /^Pause / });
  await pause.click();
  await expect(dialog.getByText(/Tomorrow 09:07/)).toBeVisible();
  await pause.click();
  await expect(dialog.getByRole("button", { name: /^Resume / })).toBeVisible();
  expect(stamps).toEqual([first, "edited"]);
});

test("changing look preserves links and reflows at 200% zoom", async ({ page }) => {
  await page.setViewportSize({ width: 800, height: 1200 });
  const desk = await read(page, "/api/work/desk");
  const own = await read(page, "/api/work/own");
  const jobs = await read(page, "/api/work/jobs");
  for (const path of ["/app/today", agenda, "/app/work?container=default&task=" + desk.task.id,
    "/app/work?own=" + own.tasks[0].id, "/app/work/jobs?id=" + jobs.jobs[0].id]) {
    await page.goto(path);
    await expect(page.locator("h1")).toBeVisible();
    await page.evaluate(() => localStorage.setItem("dom-look", "new"));
    await page.reload();
    await expect(page.locator(scope).first()).toBeVisible();
    await page.evaluate(() => { document.documentElement.style.zoom = "2"; });
    await expect(page.locator("h1")).toBeVisible();
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(path);
    await fit(page);
    await page.evaluate(() => localStorage.removeItem("dom-look"));
  }
});

test("calendar permission changes clear previously shown titles on both pages", async ({ page }) => {
  await look(page);
  const list = await read(page, "/api/work/reminders");
  const home = await read(page, "/api/home");
  await page.route("**/api/work/reminders", route => route.fulfill({ json: { ...list, now, timezone: zone } }));
  await page.route("**/api/home", route => route.fulfill({ json: { ...home, now: { ...home.now, iso: now }, surfacing: [] } }));
  let allowed = true;
  await page.route("**/api/home/calendar*", route => route.fulfill({ json: {
    status: allowed ? "ok" : "off", reason: allowed ? "" : "Calendar Read is off.", timezone: zone,
    events: allowed ? [{ ...event, at: "2027-01-16T00:45:00+08:00" }] : [],
  }}));
  for (const path of [agenda, "/app/today"]) {
    allowed = true;
    await page.goto(path);
    await expect(page.getByText(event.text)).toBeVisible();
    allowed = false;
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(page.getByText("Calendar Read is off.", { exact: false })).toBeVisible();
    await expect(page.getByText(event.text)).toHaveCount(0);
  }
});

test("Preview binds output to the displayed job revision", async ({ page }) => {
  await look(page);
  const data = await read(page, "/api/work/jobs");
  data.enabled = true;
  const job = data.jobs.find((row: { status: string }) => row.status === "active");
  const first = job.updated_at;
  await page.route("**/api/work/jobs", route => route.fulfill({ json: data }));
  let expected: string | undefined;
  await page.route("**/api/work/jobs/preview", route => {
    expected = route.request().postDataJSON().expected;
    job.updated_at = "edited";
    job.next_run = "Tomorrow 09:07";
    return route.fulfill({ json: { ...data, ok: true, state: "preview", text: "Old output", cost: 0, detail: "" } });
  });
  await page.goto("/app/work/jobs");
  await page.getByRole("list", { name: "Scheduled jobs" }).getByRole("button", { name: new RegExp(job.title) }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: /^Preview / }).click();
  await expect(dialog.getByText(/Tomorrow 09:07/)).toBeVisible();
  expect.soft(expected).toBe(first);
  await expect(dialog.getByText("Old output")).toHaveCount(0);
});

test("Agenda refreshes settled and advanced reminders on tick and return", async ({ page }) => {
  await look(page);
  await page.clock.install();
  const data = await read(page, "/api/work/reminders");
  const row = { ...data.reminders[0], status: "active", due_at: "2027-01-15T23:30:00+08:00" };
  const reminders = ["Fired sample", "Cancelled sample", "Repeat sample"].map((text, i) =>
    ({ ...row, text, id: "r00000000000000" + i, repeat: i === 2 ? "daily" : "" }));
  await page.route("**/api/work/reminders", route => route.fulfill({ json: { ...data, now, reminders } }));
  await page.goto(agenda);
  const late = page.getByRole("list", { name: "Overdue" });
  await expect(late).toContainText("Fired sample");
  reminders[0].status = "done";
  reminders[2].due_at = "2027-01-17T23:30:00+08:00";
  await page.clock.fastForward(15001);
  await expect(late).not.toContainText("Fired sample");
  await expect(late).not.toContainText("Repeat sample");
  await expect(page.getByRole("list", { name: "Repeating" })).toContainText("Repeat sample");
  reminders[1].status = "cancelled";
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(late).toHaveCount(0);
});

test("Today distinguishes no upcoming events from incomplete coverage", async ({ page }) => {
  await look(page);
  for (const reason of ["", "Calendar results are incomplete."]) {
    await page.route("**/api/home/calendar*", route => route.fulfill({ json: {
      status: reason ? "partial" : "ok", reason, now, timezone: zone, events: [],
    }}));
    await page.goto("/app/today");
    await expect(page.getByText(reason || "No upcoming events.")).toBeVisible();
    if (reason) await expect(page.getByText("No upcoming events.")).toHaveCount(0);
  }
});

test("a phone can go from Own work to desktop traces without guessing the task type", async ({page}) => {
  await look(page);
  await page.setViewportSize({width:375,height:600});
  const own = await read(page, "/api/work/own");
  await page.goto("/app/work?own=" + own.tasks[0].id);
  await expect(page.getByText(/own work has no Inspect trace/)).toBeVisible();
  await page.getByRole("button", {name:/Show desktop tasks/}).click();
  const filter = page.getByRole("button", {name:"Desktop only"});
  await expect(filter).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", {name:/Actions for own work/})).toHaveCount(0);
  await page.getByRole("button", {name:/Actions for desktop task/}).first().click();
  await page.getByRole("menuitem", {name:"Inspect activity"}).click();
  await expect(page.getByRole("tab", {name:"Activity"})).toHaveAttribute("aria-selected", "true");
  await fit(page);
});

test("Agenda date and time stay aligned with the other fields on a narrow phone", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 600 });
  const { form } = await openForm(page);
  // Exercise native controls that add padding outside their declared width, as on iOS.
  await page.evaluate(() => {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(':where(input[type=date], input[type=time]) { box-sizing: content-box; }');
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
  });
  for (const width of [375, 320, 390]) {
    await page.setViewportSize({ width, height: 600 });
    const reference = (await form.getByLabel("Reminder", { exact: true }).boundingBox())!;
    for (const label of ["Date", "Time"]) {
      const field = form.getByLabel(label, { exact: true });
      const box = (await field.boundingBox())!;
      expect(Math.abs(box.x - reference.x)).toBeLessThan(1);
      expect(Math.abs(box.width - reference.width)).toBeLessThan(1);
      expect(box.height).toBeGreaterThanOrEqual(44);
    }
  }
});
