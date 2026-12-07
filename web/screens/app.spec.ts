import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { PREVIEW_PORT as PORT } from "./preview";

/** tests/web_preview.py's NOW: the fictional Dom's clock, which the browser's is pinned to. */
const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const viewports = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 900 } } as const;
const pages: { name: string; path: string; heading: string; tab?: string; click?: string; fill?: [string, string]; link?: string; menu?: boolean; phoneOnly?: boolean; desktopOnly?: boolean; folded?: boolean; soul?: string; region?: string; sending?: boolean; strip?: string; peek?: boolean; long?: boolean; all?: boolean; full?: boolean }[] = [
  // The shell on a page that shows where the utility pages live (Today's tabs) and Waiting for you at the sidebar's foot.
  { name: "shell", path: "/app/work/reminders", heading: "Reminders" },
  // Today, its own place in the chat-first navigation: the day at a glance, with Tasks, Reminders and Own work beside it.
  { name: "home", path: "/app/today", heading: "Good evening." },
  // The desktop sidebar folded to its rail of icons; the page takes back the room.
  { name: "sidebar-folded", path: "/app/work/reminders", heading: "Reminders", folded: true, desktopOnly: true },
  // The gallery, captured as a full page: its Work list is a pane on a desktop and ten strips with See all on a phone.
  { name: "gallery", path: "/app/gallery", heading: "Component library", full: true },
  // The strip list with one strip's details open: beside the list's pane on a desktop, in a bottom sheet on a phone.
  { name: "gallery-strip-detail", path: "/app/gallery", heading: "Component library", strip: "Sign in to the library site", full: true },
  // A phone's See all: the whole Work list as its own screen, with its filter bar and count.
  { name: "gallery-see-all", path: "/app/gallery", heading: "Component library", all: true, phoneOnly: true },
  // Deep in the long Work list (its pane, or the phone's full view): a date group stuck to the top, back to top below.
  { name: "gallery-long", path: "/app/gallery", heading: "Component library", long: true },
  // The folded rail opened for a look by a resting mouse: over the page, which keeps its width.
  { name: "sidebar-peek", path: "/app/work/reminders", heading: "Reminders", folded: true, peek: true, desktopOnly: true },
  { name: "settings-models", path: "/app/system", heading: "Settings" },
  { name: "settings-providers", path: "/app/system", heading: "Settings", tab: "Providers" },
  { name: "settings-permissions", path: "/app/system", heading: "Settings", tab: "What Dom may do" },
  // Provider setup, and a role's editor with its model picker open on the provider's fetched list.
  { name: "settings-provider-editor", path: "/app/system", heading: "Settings", tab: "Providers", click: "Add provider" },
  { name: "settings-model-picker", path: "/app/system", heading: "Settings", click: "Edit Chat", fill: ["Model ID", "example/c"] },
  // Triage's editor with its picker open on OpenRouter's decision models (E71).
  { name: "settings-triage-picker", path: "/app/system", heading: "Settings", click: "Edit Triage", fill: ["Model ID", "decider"] },
  // A studio cloud backup's editor: provider, model from OpenRouter's video list, key, voice path and data policy.
  { name: "settings-studio-backup", path: "/app/system", heading: "Settings", click: "Add backup for video notes" },
  // The media limits editor on its own: what is left in the owner's DM and each chat type's limits.
  { name: "settings-media-limits", path: "/app/system", heading: "Settings", tab: "What Dom may do", region: "Media limits" },
  // Assistant mode's schedule: both times, and what became of each message's last day.
  { name: "settings-assistant", path: "/app/system", heading: "Settings", tab: "What Dom may do", region: "Assistant schedule" },
  // Scheduled jobs limits: daily budget, per-run budget and active job cap, each with No limit.
  { name: "settings-jobs", path: "/app/system", heading: "Settings", tab: "What Dom may do", region: "Job limits" },
  // "What other chats may know": the mode, covers, the hold, the note's sound and the pinned checks model.
  { name: "settings-activity-sharing", path: "/app/system", heading: "Settings", tab: "What Dom may do", region: "Activity sharing" },
  // Services (E81): each with its state, detail, fields (secrets only as set or not set) and Test.
  { name: "settings-services", path: "/app/system", heading: "Settings", tab: "Services" },
  // Spend (E86): today and the month against the caps, each area, 30 days by area and the cap editor.
  { name: "system-spend", path: "/app/system/spend", heading: "Spend" },
  // Library → Media (R9): kept media as strips, one opened with its photo, task files and exports.
  { name: "work-library", path: "/app/work/library", heading: "Media" },
  { name: "work-library-detail", path: "/app/work/library", heading: "Media", strip: "Dom on a park bench" },
  // Search by meaning: the mode switch in the field set to Meaning, and what it found.
  { name: "search-meaning", path: "/app/search?q=train&mode=meaning", heading: "Search" },
  { name: "chats", path: "/app/chats", heading: "Chats" },
  { name: "chats-personality", path: "/app/chats", heading: "Chats", click: "Personality" },
  { name: "memory", path: "/app/memory", heading: "Memory" },
  // Review: what waits for the owner (memory edits, imports, facts Dom is unsure of) and the health of his notes.
  { name: "memory-review", path: "/app/memory/review", heading: "Memory" },
  // A person's notes by name, previewed: source tags and pins as chips, not text.
  { name: "memory-person", path: "/app/memory?file=memory/people/4002.md", heading: "Memory" },
  // A person's Preferred name button, and the form it opens (the name, what it changes, Save).
  { name: "memory-person-name", path: "/app/memory?file=memory/people/4002.md", heading: "Memory", click: "Preferred name" },
  // Every core memory, who pinned it and why.
  { name: "memory-core", path: "/app/memory", heading: "Memory", click: "Core memories" },
  // Dom's world: the life sheet with when and why he last changed it, and the places with a reference photo.
  { name: "memory-world", path: "/app/memory/world", heading: "World" },
  // What other chats may know (PAC): what is live with a line in its hold, what waits, the chats, the list, the levels,
  // what Dom noticed, covers, the retired list, health and history; then the Carried history of what each chat heard.
  { name: "memory-activities", path: "/app/memory/activities", heading: "Activities" },
  { name: "memory-carried", path: "/app/memory/carried", heading: "Carried history" },
  // On a phone the list is its own screen and a file opens full width; on a desktop the list stays beside it.
  { name: "memory-file", path: "/app/memory", heading: "Memory", click: "MEMORY.md" },
  // A memory file rendered as markdown: headings, a list, a code span, a link and a quote.
  { name: "memory-preview", path: "/app/memory?file=SOUL.md", heading: "Memory", tab: "Preview" },
  // Work: one task list (desktop tasks and Dom's own) under the computer with a handoff waiting for the owner, then
  // a task opened from a link, how Dom's own work runs with his skills, reminders and a brief.
  { name: "work-desk", path: "/app/work", heading: "Tasks" },
  { name: "work-task", path: "/app/work?task=2", heading: "Tasks" },
  { name: "work-own", path: "/app/work/own-work", heading: "Own work" },
  { name: "work-reminders", path: "/app/work/reminders", heading: "Reminders" },
  { name: "work-jobs", path: "/app/work/jobs", heading: "Jobs" },
  { name: "work-briefs", path: "/app/work/briefs", heading: "Briefs" },
  // The shared workspace (W3): the folder Dom and his desktop share, browsed and previewed.
  { name: "work-files", path: "/app/work/files", heading: "Files" },
  { name: "work-files-preview", path: "/app/work/files", heading: "Files", click: "notes.md" },
  // Guest desktop (E111): the screenshots a task for a group sent to its chat, kept apart from the workspace.
  { name: "work-files-guest", path: "/app/work/files", heading: "Files", click: "Guest desktop" },
  // System and Waiting: plugins with their panel, a plugin's code review, spend, the turn log and what waits for the owner.
  { name: "system-plugins", path: "/app/system/plugins", heading: "Plugins" },
  { name: "system-plugin-review", path: "/app/system/plugins", heading: "Plugins", link: "Review code of trip_planner" },
  { name: "system-usage", path: "/app/system/usage", heading: "Usage" },
  // What Dom is told he can do, and each chat's real context: window against the budget, notes loaded, cache.
  { name: "system-context", path: "/app/system/context", heading: "Context" },
  { name: "system-context-capabilities", path: "/app/system/context", heading: "Context", tab: "Capabilities" },
  { name: "system-turns", path: "/app/system/turns", heading: "Turn log" },
  // One turn's details: timing, model calls with their cache and prompt fingerprint.
  { name: "system-turn-detail", path: "/app/system/turns", heading: "Turn log", strip: "Replied in 2 bubbles" },
  // One turn's full trace on its own page (the Turn log's link for any chat).
  { name: "system-turn-trace", path: "/app/system/turns/900", heading: "Turn 900" },
  // Talk, where the dashboard opens: the owner DM with a message typed on the dashboard, then the same conversation
  // with Trace on and the turn's audit open (tests/web_preview.py seed_talk).
  { name: "talk", path: "/app", heading: "Dom" },
  { name: "talk-trace", path: "/app?trace=1&turn=900", heading: "Dom" },
  { name: "waiting", path: "/app/waiting", heading: "Waiting for you" },
  // A message Dom drafted that waits out its undo window, above the rest (the answer is added to the preview's).
  { name: "waiting-sending", path: "/app/waiting", heading: "Waiting for you", sending: true },
  // The phone's menu, open over a page: every destination with its tabs, and what waits for the owner.
  { name: "menu", path: "/app/work/briefs", heading: "Briefs", menu: true, phoneOnly: true },
  // A chat's recent messages, and the soul request on its own screen.
  { name: "chats-messages", path: "/app/chats", heading: "Chats", click: "Messages in Weekend crew" },
  // Your DM's recent messages as Talk's bubbles: Dom's on the left with the (i) for his turn, yours on the right.
  { name: "chats-dm", path: "/app/chats", heading: "Chats", click: "Messages in Your DM" },
  // The search page: grouped hits, with another chat's message shown as a preview only.
  { name: "search", path: "/app/search?q=plan", heading: "Search" },
  { name: "memory-soul", path: "/app/memory", heading: "Memory", click: "Talk to Dom about his soul and world" },
  // The soul conversation with a reply and its proposed edit (the answer is canned here: the route itself runs below).
  { name: "memory-soul-chat", path: "/app/memory", heading: "Memory", click: "Talk to Dom about his soul and world", soul: "Would you mention board games?" },
  // The same conversation opened from the World page: WORLD.md beside it, and Back returns to World.
  { name: "memory-soul-world", path: "/app/memory?talk=world&from=world", heading: "Memory" },
];

/** Collect every CSP violation and every request that leaves Dom's origin. */
/** The public ids the preview's seeded rows carry (tests/web_preview.py gives them the numbers its old links use), found by what each row says. */
async function seeded(page: Page) {
  const get = async (path: string) => (await page.request.get(path)).json();
  const reminders: { id: string; text: string }[] = (await get("/api/work/reminders")).reminders;
  const reminder = (text: string) => reminders.find((row) => row.text === text)!.id;
  return {
    desk: (await get("/api/work/desk")).history.find((row: { brief: string }) => row.brief.startsWith("Look up opening hours")).id as string,
    own: (await get("/api/work/own")).tasks.find((row: { goal: string }) => row.goal.startsWith("Check the weather page")).id as string,
    water: reminder("Water the plants"),
    trains: reminder("Check train times for Saturday"),
    charger: reminder("Pack a charger"),
  };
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
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      console.error(`Refused to: ${event.violatedDirective} ${event.blockedURI}`);
    });
  });
  return problems;
}

/** The gallery's long Work list (the whole list, not the phone's preview). */
const workPane = (page: Page) => page.locator('[data-pane]:has([aria-label="Tasks, newest first"])');
const workCount = (page: Page) => workPane(page).locator("[data-count]");

/** Scroll the long Work list by `screens` of what scrolls it, or to its end: its pane on a desktop, the full view
 *  on a phone, or the page when it shows the whole list. */
async function scrollWork(page: Page, screens?: number) {
  await workPane(page).evaluate((pane, screens) => {
    const view = pane.closest<HTMLElement>("[role=dialog]");
    const scroller = view ?? (getComputedStyle(pane).overflowY === "auto" ? pane : null);
    if (scroller) {
      const from = view ? pane.offsetTop : 0;
      scroller.scrollTop = screens === undefined ? scroller.scrollHeight : from + screens * scroller.clientHeight;
    } else {
      // The page: to the list's end (not the page's, which would jump past the list's end unseen), or down it.
      const box = pane.getBoundingClientRect();
      scrollTo(0, scrollY + (screens === undefined ? box.bottom - innerHeight : box.top + screens * innerHeight));
    }
  }, screens);
}

/** Answer the soul conversation with a fixed reply and the seeded soul edit, so the screens change no state. */
async function cannedSoulReply(page: Page) {
  await page.route("**/api/memory/soul", async (route) => {
    const memory = await (await page.request.get("/api/memory")).json();
    const edit = memory.edits.find((item: { kind: string }) => item.kind === "soul_edit");
    await route.fulfill({
      json: {
        reply: "I'd keep the quiet evenings, but I do light up over a **board game**. Want me to say so?",
        proposal: { id: edit.id, diff: edit.diff },
        imports: memory.imports,
        edits: memory.edits,
        organizing: memory.organizing,
        organizing_full: memory.organizing_full,
        organizing_stuck: memory.organizing_stuck,
        organizing_disputed: memory.organizing_disputed,
      },
    });
  });
}

/** The preview's Waiting list with one message that goes out by itself in 30 s, and the sidebar's count to match. The
 * cancel answers with the list as it was; `cancelled` records what was asked. */
const SEND = {
  id: 7, proposal_id: 41, title: "Weekend crew", text: "Lunch on Saturday is at 2, see you at the harbour.",
  reason: "You asked Dom to tell the crew.", kind: "message", seconds_left: 30,
};
async function pendingSend(page: Page, cancelled: number[] = [], send: typeof SEND | (Omit<typeof SEND, "seconds_left"> & { seconds_left: null }) = SEND) {
  let gone = false;
  await page.route(/\/api\/waiting(\/cancel-send|\?.*)?$/, async (route) => {
    const request = route.request();
    const post = request.method() === "POST";
    if (post && !request.url().endsWith("/cancel-send")) return route.fallback();
    const base = await (await page.request.get("/api/waiting")).json();
    if (post) {
      cancelled.push(request.postDataJSON().id);
      gone = true;
    }
    const sending = gone ? [] : [send];
    const answer = { ...base, sending, count: base.count + sending.length };
    await route.fulfill({ json: post ? { ...answer, ok: true, message: "Cancelled. Nothing was sent." } : answer });
  });
  await page.route("**/api/shell", async (route) => {
    try {
      const shell = await (await route.fetch()).json();
      await route.fulfill({ json: { ...shell, waiting: shell.waiting + (gone ? 0 : 1) } });
    } catch {
      // the page was closed while the answer was on its way
    }
  });
}

for (const scheme of ["dark", "light"] as const) {
  for (const [device, viewport] of Object.entries(viewports)) {
    test.describe(`${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme });

      test("waiting: an imported reminder can be approved and assistant work can be dismissed", async ({ page }, info) => {
        const problems = await watch(page);
        await page.route(/\/api\/waiting\?kind=reminder/, async (route) => {
          const response = await route.fetch();
          const data = await response.json();
          const common = { type: "proposal", kind: "reminder", label: "Reminder imported from ChatGPT" };
          await route.fulfill({ response, json: { ...data, count: 2, cards: [
            { ...common, id: "p000000000000001", title: "Stretching", text: "Daily, starting 2026-12-01 20:10", can_approve: true, unavailable: "" },
            {
              ...common,
              id: "p000000000000002",
              title: "Send a morning market brief",
              text: "Daily, starting 2026-12-01 09:00\nTurn on scheduled jobs in Settings to run this.",
              can_approve: false,
              unavailable: "Turn on scheduled jobs in Settings to run this.",
              can_make_job: false,
            },
          ] } });
        });
        await page.goto("/app/waiting");
        await page.getByRole("combobox", { name: "Kind" }).selectOption("reminder");
        const reminder = page.getByRole("group", { name: /Stretching/ });
        const task = page.getByRole("group", { name: /Send a morning market brief/ });
        await expect(reminder.getByRole("button", { name: "Approve" })).toBeVisible();
        await expect(reminder.getByText("Daily, starting 2026-12-01 20:10")).toBeVisible();
        await expect(task.getByText("Daily, starting 2026-12-01 09:00")).toBeVisible();
        await expect(task.getByText("Turn on scheduled jobs in Settings to run this.")).toBeVisible();
        await expect(task.getByRole("button", { name: "Approve" })).toHaveCount(0);
        await expect(task.getByRole("button", { name: "Make it a job" })).toHaveCount(0);
        await expect(task.getByRole("button", { name: "Dismiss" })).toBeVisible();
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await page.screenshot({ path: info.outputPath("imported-reminders-waiting.png"), fullPage: true });
        expect(problems).toEqual([]);
      });

      test("memory review: an imported reminder can be approved and assistant work can be dismissed", async ({ page }, info) => {
        const problems = await watch(page);
        await page.route(/\/api\/memory$/, async (route) => {
          const response = await route.fetch();
          const data = await response.json();
          const common = { kind: "reminder", label: "Reminder imported from ChatGPT" };
          await route.fulfill({ response, json: { ...data, reminders: [
            { ...common, id: "p000000000000001", title: "Stretching", text: "Daily, starting 2026-12-01 20:10", can_approve: true, unavailable: "" },
            {
              ...common,
              id: "p000000000000002",
              title: "Send a morning market brief",
              text: "Daily, starting 2026-12-01 09:00\nTurn on scheduled jobs in Settings to run this.",
              can_approve: false,
              unavailable: "Turn on scheduled jobs in Settings to run this.",
              can_make_job: false,
            },
          ] } });
        });
        await page.goto("/app/memory/review");
        const reminder = page.getByRole("group", { name: /Stretching/ });
        const task = page.getByRole("group", { name: /Send a morning market brief/ });
        await expect(reminder.getByRole("button", { name: "Approve" })).toBeVisible();
        await expect(reminder.getByText("Daily, starting 2026-12-01 20:10")).toBeVisible();
        await expect(task.getByText("Daily, starting 2026-12-01 09:00")).toBeVisible();
        await expect(task.getByText("Turn on scheduled jobs in Settings to run this.")).toBeVisible();
        await expect(task.getByRole("button", { name: "Approve" })).toHaveCount(0);
        await expect(task.getByRole("button", { name: "Make it a job" })).toHaveCount(0);
        await expect(task.getByRole("button", { name: "Dismiss" })).toBeVisible();
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await page.screenshot({ path: info.outputPath("imported-reminders-memory-review.png"), fullPage: true });
        expect(problems).toEqual([]);
      });

      test("waiting: job card shows details, edit form with sleep glyph, preview, and Make it a job conversion", async ({ page }, info) => {
        const problems = await watch(page);
        let cards = [
          {
            type: "proposal",
            id: "p000000000000010",
            kind: "reminder",
            label: "Reminder imported from ChatGPT",
            title: "Send a morning market brief",
            text: "Daily, starting 2026-12-01 09:00\nDom can't run this assistant task on a schedule yet.",
            can_approve: false,
            unavailable: "Dom can't run this assistant task on a schedule yet.",
            can_make_job: true,
          },
          {
            type: "proposal",
            id: "p000000000000011",
            kind: "job",
            label: "From your DM",
            title: "Morning tech brief",
            instruction: "Send the top three tech headlines.",
            queries: ["top tech news {today}"],
            days: 31,
            at: "02:30",
            schedule: "Weekdays 02:30",
            can_approve: true,
            unavailable: "",
            jobs_enabled: true,
            in_sleep_hours: true,
            estimated_cost: 0.03,
            preview: { state: "preview", text: "1. Example story", cost: 0.03, detail: "" },
          },
        ];
        await page.route(/\/api\/waiting(\?.*)?$/, async (route) => {
          const response = await route.fetch();
          const data = await response.json();
          await route.fulfill({
            response,
            json: { ...data, count: cards.length, jobs_enabled: true, sleep_hours: { start: "23:59", end: "07:30" }, cards },
          });
        });
        await page.route("**/api/waiting/reminder/to-job", async (route) => {
          const response = await route.fetch();
          cards = [
            cards[1],
            {
              type: "proposal",
              id: "p000000000000012",
              kind: "job",
              label: "Imported from ChatGPT",
              title: "Market brief",
              instruction: "Send market headlines.",
              queries: ["market headlines {today}"],
              days: 127,
              at: "09:00",
              schedule: "Daily 09:00",
              can_approve: true,
              unavailable: "",
              jobs_enabled: true,
              in_sleep_hours: false,
              estimated_cost: null,
              preview: null,
            } as any,
          ];
          const base = await (await page.request.get("/api/waiting")).json();
          await route.fulfill({
            status: 200,
            json: {
              ...base,
              ok: true,
              message: "Created job card: Market brief",
              job_id: "p000000000000012",
              count: cards.length,
              jobs_enabled: true,
              sleep_hours: { start: "23:59", end: "07:30" },
              cards,
            },
          });
        });
        await page.route("**/api/waiting/job/edit", async (route) => {
          const payload = route.request().postDataJSON();
          cards = cards.map((c) =>
            c.id === payload.id
              ? {
                  ...c,
                  title: payload.title,
                  instruction: payload.instruction,
                  queries: payload.queries,
                  days: payload.days,
                  at: payload.at,
                  schedule: "Daily 09:00",
                  preview: null,
                  estimated_cost: null,
                  in_sleep_hours: false,
                }
              : c,
          );
          const base = await (await page.request.get("/api/waiting")).json();
          await route.fulfill({
            status: 200,
            json: {
              ...base,
              ok: true,
              message: "Saved job draft.",
              count: cards.length,
              jobs_enabled: true,
              sleep_hours: { start: "23:59", end: "07:30" },
              cards,
            },
          });
        });

        await page.goto("/app/waiting");
        const jobCard = page.getByRole("group", { name: /Morning tech brief/ });
        await expect(jobCard.getByText("Weekdays 02:30")).toBeVisible();
        await expect(jobCard.getByText("≈ $0.03 a run")).toBeVisible();
        await expect(jobCard.getByRole("button", { name: "Runs during Dom's sleep hours" })).toBeVisible();
        await expect(jobCard.getByText("top tech news {today}")).toBeVisible();
        await expect(jobCard.getByText("Preview (not sent)")).toBeVisible();
        await expect(jobCard.getByText("1. Example story")).toBeVisible();
        await page.screenshot({ path: info.outputPath("waiting-job-card.png"), fullPage: true });
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);

        const remCard = page.getByRole("group", { name: /Send a morning market brief/ });
        await remCard.getByRole("button", { name: "Make it a job" }).click();
        const converted = page.getByRole("group", { name: /Market brief/ });
        await expect(converted.getByLabel("Title")).toHaveValue("Market brief");
        await expect(converted.getByRole("button", { name: "Mon" })).toHaveAttribute("aria-pressed", "true");
        await page.screenshot({ path: info.outputPath("waiting-job-edit.png"), fullPage: true });
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await converted.getByRole("button", { name: "Save changes" }).click();
        await expect(converted.getByText("Daily 09:00")).toBeVisible();
        expect(problems).toEqual([]);
      });

      test("waiting: a small note edit is one line with its changed words struck through and underlined", async ({ page }, info) => {
        const problems = await watch(page);
        await page.route(/\/api\/waiting\?kind=memory_edit/, async (route) => {
          const response = await route.fetch();
          const data = await response.json();
          const card = {
            type: "proposal", id: "p000000000000003", kind: "memory_edit", label: "Memory edit", title: "memory/MEMORY.md: Trains run less often",
            file: "memory/MEMORY.md",
            diff: [
              "--- a/memory/MEMORY.md", "+++ b/memory/MEMORY.md", "@@ -1 +1 @@",
              { words: [["=", "- Harbour trains <b>run</b> every "], ["-", "20"], ["+", "30"], ["=", " minutes & stop at "], ["+", "the old "], ["=", "Central."]] },
            ],
          };
          await route.fulfill({ response, json: { ...data, count: 1, cards: [card] } });
        });
        await page.goto("/app/waiting");
        await page.getByRole("combobox", { name: "Kind" }).selectOption("memory_edit");
        const changes = page.getByRole("group", { name: "Proposed changes" });
        await expect(changes.locator("del")).toHaveText("removed: 20");
        await expect(changes.locator("ins")).toHaveText(["added: 30", "added: the old"]);
        await expect(changes.locator("del")).toHaveCSS("text-decoration-line", "line-through");
        await expect(changes.locator("ins").first()).toHaveCSS("text-decoration-line", "underline");
        // The note's own markup shows as text, on the one line.
        await expect(changes.locator("p")).toHaveCount(1);
        await expect(changes.locator("p")).toContainText("- Harbour trains <b>run</b> every removed: 20 added: 30 minutes & stop at added: the old Central.");
        await expect(changes.locator("b")).toHaveCount(0);
        const axe = await new AxeBuilder({ page }).include('[aria-label="Proposed changes"]').withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        expect(axe.violations).toEqual([]);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await page.screenshot({ path: info.outputPath("inline-note-edit.png"), fullPage: true });
        expect(problems).toEqual([]);
      });

      test("waiting: a message waiting out its undo window can be cancelled", async ({ page }) => {
        const problems = await watch(page);
        const cancelled: number[] = [];
        await page.clock.setFixedTime(PREVIEW_NOW);
        await pendingSend(page, cancelled);
        await page.goto("/app/waiting");
        const card = page.getByRole("group", { name: /To Weekend crew/ });
        await expect(card.getByText("Lunch on Saturday is at 2, see you at the harbour.")).toBeVisible();
        await expect(card.getByRole("timer")).toContainText("Goes out by itself in 30 s");
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        await card.getByRole("button", { name: "Cancel send" }).click();
        await expect(page.getByRole("status").filter({ hasText: "Cancelled. Nothing was sent." })).toBeVisible();
        await expect(card).toBeHidden();
        expect(cancelled).toEqual([SEND.id]);
        expect(problems).toEqual([]);
      });

      test("waiting: a message not yet shown in the DM has no countdown, only the cancel", async ({ page }) => {
        const problems = await watch(page);
        await page.clock.setFixedTime(PREVIEW_NOW);
        await pendingSend(page, [], { ...SEND, seconds_left: null });
        await page.goto("/app/waiting");
        const card = page.getByRole("group", { name: /To Weekend crew/ });
        await expect(card.getByRole("timer")).toContainText("Being shown to you in your DM first");
        await expect(card.getByRole("button", { name: "Cancel send" })).toBeEnabled();
        expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
        expect(problems).toEqual([]);
      });

      test("provider preset picker fills editable cloud and local fields", async ({ page }) => {
        const problems = await watch(page);
        await page.goto("/app/system");
        await page.getByRole("tab", { name: "Providers" }).click();
        await page.getByRole("button", { name: "Add provider", exact: true }).first().click();

        const picker = page.getByRole("combobox", { name: "Start from a preset" });
        await picker.focus();
        await picker.press("Enter");
        await page.getByRole("option", { name: "OpenRouter", exact: true }).click();
        await expect(page.getByLabel("Name", { exact: true })).toHaveValue("OpenRouter");
        await expect(page.getByLabel("Base URL")).toHaveValue("https://openrouter.ai/api/v1");
        await expect(page.locator("#provider-editor-key")).toHaveValue("OPENROUTER_API_KEY");
        await expect(page.getByText("OpenRouter chat uses zero data retention.")).toBeVisible();

        // OpenRouter comes once per type: media has a fixed address and its own key; decisions is the alpha API.
        await picker.click();
        await page.getByRole("option", { name: "OpenRouter media", exact: true }).click();
        await expect(page.getByRole("combobox", { name: "Type" })).toHaveText("Media");
        await expect(page.getByLabel("Base URL")).toHaveValue("https://openrouter.ai/api/v1");
        await expect(page.getByLabel("Base URL")).toHaveAttribute("readonly", "");
        await expect(page.locator("#provider-editor-key")).toHaveValue("OPENROUTER_MEDIA_API_KEY");
        await picker.click();
        await page.getByRole("option", { name: "OpenRouter decisions", exact: true }).click();
        await expect(page.getByRole("combobox", { name: "Type" })).toHaveText("Decisions");
        await expect(page.getByLabel("Base URL")).toHaveValue("https://openrouter.ai/api/alpha");
        await expect(page.getByText("OpenRouter decisions uses zero data retention.")).toBeVisible();

        // Every service the form offers has a preset: a search service fills its type, service, address and key, and the
        // menu names the preset that matches what the form holds.
        await picker.click();
        await page.getByRole("option", { name: "Firecrawl", exact: true }).click();
        await expect(page.getByRole("combobox", { name: "Type" })).toHaveText("Web search");
        await expect(page.getByRole("combobox", { name: "Service" })).toHaveText("Firecrawl");
        await expect(page.getByLabel("Base URL")).toHaveValue("https://api.firecrawl.dev/v1");
        await expect(page.locator("#provider-editor-key")).toHaveValue("FIRECRAWL_API_KEY");
        await expect(picker).toHaveText("Firecrawl");
        await page.getByLabel("Base URL").fill("https://search.example.test/v1");
        await expect(picker).toHaveText("Custom");

        await picker.click();
        await page.getByRole("option", { name: "Ollama", exact: true }).click();
        await expect(page.getByLabel("Base URL")).toHaveValue("http://localhost:11434/v1");
        await expect(page.locator("#provider-editor-key")).toHaveValue("");
        await expect(page.getByText("OpenRouter chat uses zero data retention.")).toHaveCount(0);
        await page.getByLabel("Base URL").fill("http://ollama:11434/v1");
        await expect(page.getByLabel("Base URL")).toHaveValue("http://ollama:11434/v1");
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
        expect(problems).toEqual([]);
      });

      for (const { name, path, heading, tab, click, fill, link, menu, phoneOnly, desktopOnly, folded, soul, region, sending, strip, peek, long, all, full } of pages) {
        if (phoneOnly && device !== "phone") continue;
        if (desktopOnly && device !== "desktop") continue;
        test(name, async ({ page }) => {
          const problems = await watch(page);
          if (folded) await page.addInitScript(() => localStorage.setItem("dom-sidebar", "collapsed"));
          // The preview's clock (tests/web_preview.py NOW): relative times and date groups hold in every baseline.
          await page.clock.setFixedTime(PREVIEW_NOW);
          if (soul) await cannedSoulReply(page);
          if (sending) await pendingSend(page);
          const response = await page.goto(path);
          expect(response?.headers()["content-security-policy"]).toContain("default-src 'self'");
          await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
          if (link) {
            await page.getByRole("link", { name: link }).click();
            await expect(page.getByRole("button", { name: "I've read this code" })).toBeVisible();
          }
          if (tab) await page.getByRole("tab", { name: tab }).click();
          if (click) await page.getByRole("button", { name: click, exact: true }).first().click();
          if (strip) await page.getByRole("button", { name: new RegExp(`^${strip}`) }).click();
          if (soul) {
            await page.getByRole("textbox", { name: "Message to Dom" }).fill(soul);
            await page.keyboard.press("Enter");
            await expect(page.getByText("Proposed change to SOUL.md")).toBeVisible();
          }
          if (fill) {
            await page.getByLabel(fill[0]).first().fill(fill[1]);
            await expect(page.getByRole("listbox").getByRole("option").first()).toBeVisible();
          }
          await page.waitForLoadState("networkidle");
          await page.evaluate(() => document.fonts.ready);
          // Nothing on any page is wider than the screen: long results wrap or scroll inside their own box.
          expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
          if (menu) {
            await page.getByRole("button", { name: /^Menu/ }).click();
            await expect(page.getByRole("dialog")).toBeVisible();
          } else if (all || long) {
            // Desktop: the list's column at the top of the screen. Phone: See all opens the full view.
            if (device === "desktop") await workPane(page).evaluate((pane) => pane.parentElement!.scrollIntoView());
            else {
              await page.getByRole("button", { name: "See all (400)" }).click();
              const fullList = page.getByRole("dialog", { name: "Tasks" });
              await expect(fullList).toBeVisible();
              // With screenshots skipped, Axe can measure partially transparent colors.
              await expect(fullList).toHaveCSS("opacity", "1");
            }
            if (long) {
              // The end brings exactly one more page; then 2.2 screens down, back to top shows.
              await scrollWork(page);
              await expect(workCount(page)).toHaveText("Showing 100 of 400");
              await scrollWork(page, 2.2);
              await expect(page.getByRole("button", { name: "Back to the top of the list" })).toBeVisible();
            }
          } else if (!full) {
            // Grow the viewport to the whole page, so the desktop sidebar sits where a person sees it instead of
            // where a full-page capture would stitch it.
            const height = await page.evaluate(() => document.documentElement.scrollHeight);
            await page.setViewportSize({ width: viewport.width, height: Math.max(viewport.height, height) });
          }
          if (strip && device === "phone") await expect(page.getByRole("dialog")).toBeVisible();
          if (peek) {
            await page.locator("#sidebar-nav").hover({ position: { x: 20, y: 200 } });
            await expect(page.locator("aside[data-peek]")).toBeVisible();
          }
          if (region) {
            // One part of the page, captured on its own.
            await expect(page.getByRole("region", { name: region })).toHaveScreenshot(`${name}-${device}-${scheme}.png`);
            expect(problems).toEqual([]);
            return;
          }
          // Dom's local clock ticks each second, so it is masked.
          // A page with a list pane is captured whole rather than grown: a taller viewport would only grow the pane.
          await expect(page).toHaveScreenshot(`${name}-${device}-${scheme}.png`, { mask: [page.locator("[data-clock]")], fullPage: full });
          const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
          expect(axe.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
          expect(problems).toEqual([]);
        });
      }
    });
  }
}

test.describe("interactions under the CSP", () => {
  test.use({ viewport: viewports.desktop, colorScheme: "dark" });

  test("activities: a draft's new wording the checks refuse shows why beside the field, and nothing changes", async ({ page }) => {
    const problems = await watch(page);
    const sent: unknown[] = [];
    await page.route("**/api/memory/activities/entries", async (route) => {
      sent.push(route.request().postDataJSON());
      await route.fulfill({ status: 422, json: { detail: "copies your words" } });
    });
    await page.goto("/app/memory/activities");
    const draft = page.getByRole("group", { name: "The owner is at a concert." });
    await draft.getByRole("button", { name: "Edit wording" }).click();
    const field = page.getByLabel("New wording");
    // The shape check runs as the owner types, before anything is sent.
    await field.fill("went to a gig");
    await expect(draft.getByText("It isn't a short sentence starting with 'is' or 'has'.")).toBeVisible();
    await expect(draft.getByRole("button", { name: "Save" })).toBeDisabled();
    await field.fill("is at a gig");
    await draft.getByRole("button", { name: "Save" }).click();
    await expect(draft.getByRole("alert")).toHaveText("Not saved: it copies your words.");
    expect(sent).toEqual([{ op: "edit", id: expect.any(Number), rev: 0, predicate: "is at a gig" }]);
    expect(problems).toEqual([]);
  });

  test("activities: turning a chat on opens its starting table and sends only the rows changed", async ({ page }) => {
    const problems = await watch(page);
    const sent: unknown[] = [];
    await page.route("**/api/memory/activities/chats", async (route) => {
      sent.push(route.request().postDataJSON());
      await route.fulfill({ status: 409, json: { detail: "Only approved chats can be turned on" } });
    });
    await page.goto("/app/memory/activities");
    await page.getByRole("switch", { name: "Old book club hears your activity" }).click();
    const table = page.getByRole("alertdialog", { name: "Turn on Old book club?" });
    await expect(table).toBeVisible();
    await table.getByRole("radiogroup", { name: "Working in Old book club" }).getByText("Nothing").click();
    await table.getByRole("button", { name: "Turn on" }).click();
    await expect.poll(() => sent).toEqual([{ chat_id: -4005, on: true, setup: { "f:working": "nothing" } }]);
    expect(problems).toEqual([]);
  });

  test("settings: On is offered only while the leak guard is on, and says why", async ({ page }) => {
    const problems = await watch(page);
    await page.route("**/api/memory/activities", async (route) => {
      const answer = await (await route.fetch()).json();
      await route.fulfill({ json: { ...answer, settings: { ...answer.settings, mode: "shadow", leak_guard_on: false } } });
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    const mode = page.getByRole("radiogroup", { name: "Mode" });
    await expect(mode.getByRole("radio", { name: /^On/ })).toBeDisabled();
    await expect(mode.getByRole("radio", { name: /^Shadow/ })).toBeChecked();
    await mode.getByText("On", { exact: true }).hover();
    await expect(page.locator("[data-slot=tooltip-content]")).toContainText("On needs the leak guard");
    expect(problems).toEqual([]);
  });

  test("files: guest desktop lists a task's screenshots, loads them, and deletes one only after a confirm", async ({ page }) => {
    const problems = await watch(page);
    const deleted: unknown[] = [];
    await page.route("**/api/guest-files/delete", async (route) => {
      deleted.push(route.request().postDataJSON());
      await route.fulfill({ json: { ok: true, message: "Deleted the screenshot 2-tide_table.png." } });
    });
    await page.goto("/app/work/files");
    await page.getByRole("button", { name: "Guest desktop", exact: true }).click();
    const list = page.getByRole("list", { name: /^Guest desktop tasks with screenshots/ });
    await expect(list.getByText("Weekend crew")).toBeVisible();
    await expect(list.getByText(/asked by Sam/)).toBeVisible();
    const pictures = list.getByRole("img");
    await expect(pictures).toHaveCount(2);
    for (const picture of await pictures.all()) {
      await expect.poll(() => picture.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
    }
    // The workspace's own listing is not where these live.
    await page.getByRole("button", { name: "Workspace", exact: true }).click();
    await expect(page.getByText("notes.md")).toBeVisible();
    await expect(page.getByText("Weekend crew")).toHaveCount(0);
    await page.getByRole("button", { name: "Guest desktop", exact: true }).click();
    await page.getByRole("button", { name: "Delete tide table" }).click();
    await expect(page.getByRole("alertdialog")).toBeVisible();
    expect(deleted).toEqual([]);
    await page.getByRole("button", { name: "Keep it" }).click();
    expect(deleted).toEqual([]);
    await page.getByRole("button", { name: "Delete tide table" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Delete", exact: true }).click();
    await expect.poll(() => deleted).toEqual([{ token: expect.stringMatching(/^[0-9a-f]{16}$/), name: "2-tide_table.png" }]);
    expect(problems).toEqual([]);
  });

  test("files: a project shows its commits and the checks Dom's own code ran, read-only", async ({ page }) => {
    const problems = await watch(page);
    const entry = (name: string, kind: "dir" | "file") => ({ name, kind, size: kind === "file" ? 120 : null, modified: "2026-11-22T17:30:00+00:00" });
    const listing = (path: string, entries: unknown[], project: unknown = null) => ({
      area: "projects", path, writable: false, entries, truncated: false, mount_problem: null, full: false, project,
    });
    await page.route("**/api/files/list?area=projects*", async (route) => {
      const path = new URL(route.request().url()).searchParams.get("path") ?? "";
      if (path === "") return route.fulfill({ json: listing("", [entry("own", "dir"), entry("owner", "dir")]) });
      if (path === "owner") return route.fulfill({ json: listing("owner", [entry("tide-chart", "dir")]) });
      return route.fulfill({ json: listing("owner/tide-chart", [entry("app.py", "file"), entry("dom-project.toml", "file")], {
        build: "d2", checked_at: "2026-11-22T17:30:00+00:00",
        checks: { built: true, tests: "fail", runs: "yes", outcome: "partial", required: "build_test_run" },
        commits: [
          { sha: "4f1c2a9e0b7d", subject: "Dom build #d2: chart the week's tides", at: "2026-11-22T17:30:00+00:00" },
          { sha: "9a03be51c2f4", subject: "Start tide-chart", at: "2026-11-22T17:10:00+00:00" },
        ],
      }) });
    });
    await page.goto("/app/work/files");
    await page.getByRole("button", { name: "Projects", exact: true }).click();
    await expect(page.getByText("What Dom builds, one git repo each")).toBeVisible();
    const entries = page.getByRole("list", { name: "Files and folders" });
    await entries.getByRole("button", { name: "owner, folder" }).click();
    await entries.getByRole("button", { name: "tide-chart, folder" }).click();
    const history = page.getByRole("region", { name: "Recent commits" });
    await expect(history.getByText("Start tide-chart")).toBeVisible();
    await expect(history.getByText("Last build checked by Dom's code: built yes, tests fail, runs yes. Not done.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Upload here" })).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("files: a workspace listing that lands after switching area is dropped, so Upload never shows for the wrong place", async ({ page }) => {
    const problems = await watch(page);
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let landed = false;
    await page.route("**/api/files/list?area=workspace*", async (route) => {
      const response = await route.fetch();
      await held;
      await route.fulfill({ response });
      landed = true;
    });
    await page.goto("/app/work/files");
    await page.getByRole("button", { name: "Guest desktop", exact: true }).click();
    await expect(page.getByRole("list", { name: /^Guest desktop tasks with screenshots/ })).toBeVisible();
    release();
    await expect.poll(() => landed).toBe(true);
    await page.waitForTimeout(100); // give the late answer every chance to be (wrongly) used
    await expect(page.getByRole("button", { name: "Guest desktop", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("button", { name: "Upload here" })).toHaveCount(0);
    await expect(page.getByText("notes.md")).toHaveCount(0);

    // The same for a folder: Dom's files answers first, the held workspace answer after, and Dom's files stays.
    await page.unroute("**/api/files/list?area=workspace*");
    let releaseAgain: () => void = () => {};
    const heldAgain = new Promise<void>((resolve) => (releaseAgain = resolve));
    let landedAgain = false;
    await page.route("**/api/files/list?area=workspace*", async (route) => {
      const response = await route.fetch();
      await heldAgain;
      await route.fulfill({ response });
      landedAgain = true;
    });
    await page.getByRole("button", { name: "Workspace", exact: true }).click();
    await page.getByRole("button", { name: "Dom's files", exact: true }).click();
    const entries = page.getByRole("list", { name: "Files and folders" });
    await expect(page.getByRole("navigation", { name: "Folder" }).getByRole("button", { name: "Dom's files" })).toBeVisible();
    await expect(entries.getByRole("button", { name: "memory, folder" })).toBeVisible();
    releaseAgain();
    await expect.poll(() => landedAgain).toBe(true);
    await page.waitForTimeout(100);
    await expect(entries.getByRole("button", { name: "memory, folder" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Upload here" })).toHaveCount(0);
    await expect(page.getByText("notes.md")).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("talk: work after a turn that is written later appears in the open trace", async ({ page }) => {
    const problems = await watch(page);
    let late = false; // set once a poll has brought the studio job's part
    await page.route("**/api/talk?after=*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      if (new URL(route.request().url()).searchParams.get("trace") === "1") {
        late = true;
        data.turns = [...(data.turns ?? []), { id: 99999, turn_id: 900, kind: "after", label: "studio", at: "2026-11-22T20:24:30+00:00", outcome: "", size: 1 }];
      }
      await route.fulfill({ response, json: data });
    });
    await page.route("**/api/traces/turn/900", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      if (late) data.parts.push({ ...data.parts[0], kind: "after", label: "studio", events: [] });
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app?trace=1&turn=900");
    await expect(page.getByRole("region", { name: "Delivery" })).toBeVisible();
    await expect(page.getByRole("region", { name: "After the turn" })).toHaveCount(0);
    await expect(page.getByRole("region", { name: "After the turn" })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole("region", { name: "After the turn" })).toContainText("Studio");
    expect(problems).toEqual([]);
  });

  test("turn log: a rejected reaction shows a chip with Telegram's reason, and the week's count with its reasons", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system/turns");
    await expect(page.getByRole("heading", { name: "Turn log" })).toBeVisible();
    const count = page.locator("[data-reactions-rejected]");
    await expect(count).toHaveText("1 reaction rejected in the last 7 days");
    await count.getByRole("button", { name: "Why Telegram rejected them" }).focus();
    const tip = page.locator("[data-slot=tooltip-content]");
    await expect(tip).toContainText("REACTION_INVALID");
    await page.keyboard.press("Escape");
    await expect(tip).toHaveCount(0);
    // Only the turn Telegram refused carries the chip, and its tooltip says why.
    const chip = page.getByRole("button", { name: "Reaction rejected: REACTION_INVALID" });
    await expect(chip).toHaveCount(1);
    await chip.focus();
    await expect(tip).toHaveText("Telegram said: REACTION_INVALID");
    expect(problems).toEqual([]);
  });

  test("turn log: a triage backup is its own marker, and Fallback stays the reply model's", async ({ page }) => {
    const problems = await watch(page);
    let backupOnly = true;
    await page.route("**/api/system/turns*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const turn = data.turns.find((row: { outcome: string }) => row.outcome === "Replied in 2 bubbles");
      const call = turn.model_calls[0];
      turn.fallback = !backupOnly;
      turn.model_calls = [
        { ...call, kind: "triage", model: "acme/decider", host: "decide.example.test", fallback: true },
        { ...call, fallback: !backupOnly },
      ];
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system/turns");
    await page.getByRole("button", { name: /^Replied in 2 bubbles/ }).click();
    const details = page.locator("[data-turn-backups]");
    await expect(details).toHaveText("Triage backup");
    await expect(page.getByText("Fallback", { exact: true })).toHaveCount(0);
    await expect(page.getByRole("list", { name: "Model calls" })).toContainText("acme/decider on decide.example.test, fallback");
    // When chat itself fell back, the turn reads Fallback as well.
    backupOnly = false;
    await page.reload();
    await page.getByRole("button", { name: /^Replied in 2 bubbles/ }).click();
    await expect(page.getByText("Fallback", { exact: true })).toHaveCount(1);
    await expect(details).toHaveText("Triage backup");
    expect(problems).toEqual([]);
  });

  test("turn log: a leak-check backup is named as one, not as triage", async ({ page }) => {
    const problems = await watch(page);
    await page.route("**/api/system/turns*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const turn = data.turns.find((row: { outcome: string }) => row.outcome === "Replied in 2 bubbles");
      const call = turn.model_calls[0];
      turn.model_calls = [{ ...call, kind: "guard", model: "acme/guard", host: "decide.example.test", fallback: true }, call];
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system/turns");
    await page.getByRole("button", { name: /^Replied in 2 bubbles/ }).click();
    await expect(page.locator("[data-turn-backups]")).toHaveText("Leak-check backup");
    expect(problems).toEqual([]);
  });

  test("turn log: with no rejected reaction there is no count and no chip", async ({ page }) => {
    await page.route("**/api/system/turns*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.reactions = { days: 7, rejected: 0, latest: [] };
      for (const turn of data.turns) Object.assign(turn, { reaction_rejected: false, reaction_reasons: [] });
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system/turns");
    await expect(page.getByRole("heading", { name: "Turn log" })).toBeVisible();
    await expect(page.getByRole("group", { name: "Turns, newest first" }).getByRole("listitem").first()).toBeVisible();
    await expect(page.locator("[data-reactions-rejected]")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /^Reaction rejected/ })).toHaveCount(0);
  });

  test("strip list: a strip opens its details beside the list, Esc closes back to the strip, trash works", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    const strip = list.getByRole("button", { name: /^Sign in to the library site/ });
    await expect(strip).toHaveAccessibleName(/^Sign in to the library site so I can renew the books ?, Waiting for you/);
    await strip.focus();
    await page.keyboard.press("Enter");
    await expect(strip).toHaveAttribute("aria-expanded", "true");
    const panel = page.getByRole("region", { name: "Sign in to the library site so I can renew the books" });
    await expect(panel).toBeVisible();
    await expect(panel.getByRole("heading", { level: 2 })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(panel).toBeHidden();
    await expect(strip).toBeFocused();
    // Space opens it too; the close glyph has a tooltip and puts focus back.
    await page.keyboard.press(" ");
    await panel.getByRole("button", { name: "Close details" }).hover();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Close details" })).toBeVisible();
    await panel.getByRole("button", { name: "Close details" }).click();
    await expect(strip).toBeFocused();
    // A trailing trash glyph removes the strip, and the total counts one fewer.
    await list.getByRole("button", { name: 'Move "Tidy the photo folder by year" to the trash' }).click();
    await expect(list.getByRole("button", { name: /^Tidy the photo folder/ })).toHaveCount(0);
    await expect(workCount(page)).toHaveText("Showing 49 of 399");
    expect(problems).toEqual([]);
  });

  test("library: an item's details say where it came from, the model, and what it cost", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/work/library");
    await expect(page.getByRole("heading", { level: 1, name: "Media" })).toBeVisible();
    const list = page.getByRole("group", { name: "Media Dom sent, newest first" });
    for (const [scene, expected] of [
      ["Dom on a park bench", ["Cloud backup · openrouter.ai", "bytedance-seed/seedream-5-5", "casual", "Cosy", "Once, after looking; the second try was sent · $0.043", "$0.086"]],
      ["Dom at the harbour at dusk", ["cost pending", "harbour", "Wistful"]],
      ["Dom waving from the balcony", ["FlashHead", "6.5 s", "redone, the second try was used · local, free", "$0.021"]],
      ["Good morning, the train is at nine", ["Local studio", "Higgs TTS", "4.2 s", "local, free"]],
    ] as const) {
      await list.getByRole("button", { name: new RegExp(scene) }).click();
      const made = page.locator("dl[aria-label='How it was made']");
      for (const text of expected) await expect(made).toContainText(text);
    }
    expect(problems).toEqual([]);
  });

  test("strip list: date groups head the strips and stick to the top as they scroll", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    await expect(list.getByRole("heading", { level: 4 })).toHaveText(["Today", "Yesterday", "This week", "This month"]);
    // Each day's strips are a list named by its heading.
    await expect(list.getByRole("list", { name: "Today" }).getByRole("listitem")).toHaveCount(3);
    await expect(list.getByRole("list", { name: "Yesterday" }).getByRole("listitem")).toHaveCount(1);
    // Scrolled into "This month", its heading sits at the top of the pane with strips passing under it.
    const month = list.getByRole("heading", { name: "This month" });
    const pane = workPane(page);
    await pane.scrollIntoViewIfNeeded();
    await scrollWork(page, 1);
    await expect.poll(async () => Math.abs((await month.boundingBox())!.y - (await pane.boundingBox())!.y)).toBeLessThanOrEqual(1);
    // Older pages bring the months by name.
    await expect
      .poll(async () => {
        await scrollWork(page);
        return list.getByRole("heading", { name: "October" }).count();
      })
      .toBe(1);
    expect(problems).toEqual([]);
  });

  test("strip list: the filter bar narrows by text and status, Esc clears it before closing details", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    const count = workCount(page);
    await expect(count).toHaveText("Showing 50 of 400");
    const strips = list.locator("[data-strip]");
    /** Every strip shown matches, and the count says how many of those loaded. (A narrow filter leaves the end of
     *  the list in view, so further pages load as they would on a scroll.) */
    async function onlyMatches(match: RegExp) {
      await expect(count).toHaveText(/^\d+ of \d+ loaded match$/);
      // Read the count and the strips together: further pages may still be arriving.
      await expect
        .poll(() =>
          page.evaluate((source) => {
            const pane = document.querySelector('[data-pane]:has([aria-label="Tasks, newest first"])')!;
            const names = [...pane.querySelectorAll("[data-strip]")].map((node) => node.textContent ?? "");
            const said = Number(pane.querySelector("[data-count]")!.textContent!.split(" ")[0]);
            return said === names.length && names.length > 0 && names.every((name) => new RegExp(source).test(name));
          }, match.source),
        )
        .toBe(true);
    }
    // Open a strip, then filter: Esc in the filter empties it and leaves the details open.
    await list.getByRole("button", { name: /^Compare three standing desks/ }).click();
    const filter = page.getByRole("searchbox", { name: "Filter tasks" });
    await filter.fill("kettle");
    await expect(strips.first()).toHaveText(/kettle/);
    await onlyMatches(/kettle/);
    await filter.press("Escape");
    await expect(filter).toHaveValue("");
    await expect(page.getByRole("region", { name: "Compare three standing desks under $400" })).toBeVisible();
    await expect(count).toHaveText(/^Showing \d+ of 400$/);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("region", { name: "Compare three standing desks under $400" })).toBeHidden();
    // Status chips are toggles, and more than one can be on.
    const chips = page.getByRole("group", { name: "Status" }).first();
    await chips.getByRole("button", { name: "Failed" }).click();
    await expect(chips.getByRole("button", { name: "Failed" })).toHaveAttribute("aria-pressed", "true");
    await onlyMatches(/, Failed/);
    await chips.getByRole("button", { name: "Paused" }).click();
    await expect(list.getByRole("button", { name: /, Paused/ }).first()).toBeAttached();
    await onlyMatches(/, (Failed|Paused)/);
    await filter.fill("nothing like this");
    await expect(page.getByText("Nothing loaded matches this filter.")).toBeVisible();

    // The Turn log hands its filter to the caller, which searches on the "server"; the chat picker sits in its bar.
    const turns = page.getByRole("group", { name: "Turns, newest first" });
    await page.getByRole("searchbox", { name: "Search turns" }).fill("laugh");
    await expect(turns.getByRole("listitem")).toHaveCount(1);
    await expect(page.locator('[data-pane]:has([aria-label="Turns, newest first"]) [data-count]')).toHaveText("1 loaded");
    await page.getByRole("searchbox", { name: "Search turns" }).fill("");
    await page.getByRole("group", { name: "Status" }).last().getByRole("button", { name: "Held back" }).click();
    await expect(turns.getByRole("listitem")).toHaveCount(1);
    expect(problems).toEqual([]);
  });

  test("strip list: back to top appears two screens down, returns to the start and focuses it", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const top = page.getByRole("button", { name: "Back to the top of the list" });
    const pane = workPane(page);
    await pane.scrollIntoViewIfNeeded();
    await expect(top).toHaveCount(0);
    await scrollWork(page);
    await expect(workCount(page)).toHaveText("Showing 100 of 400");
    await scrollWork(page, 2.5);
    await expect(top).toBeVisible();
    await top.click();
    const first = page.getByRole("group", { name: "Tasks, newest first" }).getByRole("button", { name: /^Compare three standing desks/ });
    await expect(first).toBeFocused();
    await expect.poll(() => pane.evaluate((node) => node.scrollTop)).toBe(0);
    await expect(top).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("strip list: past 200 strips, off-screen ones skip rendering while the open strip and focus survive", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    const strip = list.getByRole("button", { name: /^Sign in to the library site/ });
    await strip.click();
    const panel = page.getByRole("region", { name: "Sign in to the library site so I can renew the books" });
    await expect(panel).toBeVisible();
    // Scroll on until every page is in: 400 strips.
    const count = workCount(page);
    await expect
      .poll(
        async () => {
          await scrollWork(page);
          return count.textContent();
        },
        { timeout: 20_000 },
      )
      .toBe("Showing 400 of 400");
    await expect(page.getByRole("button", { name: "Load more" })).toHaveCount(0);
    // Off screen, a strip is skipped by layout and paint but stays in the page; the open one is still open.
    expect(await list.locator("li").first().evaluate((node) => getComputedStyle(node).contentVisibility)).toBe("auto");
    await expect(strip).toHaveAttribute("aria-expanded", "true");
    await expect(panel).toBeVisible();
    // The sticky panel followed the scroll; Esc closes it and focus returns to the strip far above.
    await panel.getByRole("heading", { level: 2 }).focus();
    await page.keyboard.press("Escape");
    await expect(strip).toBeFocused();
    await expect.poll(async () => (await strip.boundingBox())!.y).toBeGreaterThanOrEqual(0);
    expect(problems).toEqual([]);
  });

  test("strip list: a failing page stops the loading and offers to try again", async ({ page }) => {
    const problems = await watch(page);
    const failures: string[] = [];
    page.on("console", (message) => message.text().startsWith("Loading more failed") && failures.push(message.text()));
    await page.goto("/app/gallery");
    await page.getByRole("switch", { name: "Pages fail" }).click();
    await scrollWork(page);
    const retry = page.getByRole("button", { name: "Couldn't load more. Try again" });
    await expect(retry).toBeVisible();
    // The end stays in view, yet the list asked once and stopped.
    await page.waitForTimeout(1000);
    expect(failures).toHaveLength(1);
    await page.getByRole("switch", { name: "Pages fail" }).click();
    await retry.click();
    await expect(workCount(page)).toHaveText(/^Showing (100|150) of 400$/);
    expect(problems).toEqual([]);
  });

  test("strip list on a desktop: the long list is a pane that fills the screen and scrolls inside, keys included", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const pane = workPane(page);
    await pane.scrollIntoViewIfNeeded();
    const height = await page.evaluate(() => document.documentElement.scrollHeight);
    // The pane fits the screen and scrolls itself; loading more pages never makes the page longer.
    expect(await pane.evaluate((node) => getComputedStyle(node).overflowY)).toBe("auto");
    const box = (await pane.boundingBox())!;
    expect(box.height).toBeGreaterThan(700);
    expect(box.height).toBeLessThanOrEqual(900);
    await scrollWork(page);
    await expect(workCount(page)).toHaveText("Showing 100 of 400");
    expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBe(height);
    // Keys scroll the pane when focus is inside it, and leave the page where it is.
    await scrollWork(page, 0);
    const first = page.getByRole("group", { name: "Tasks, newest first" }).getByRole("button", { name: /^Compare three standing desks/ });
    await first.focus();
    const pageY = await page.evaluate(() => scrollY);
    await page.keyboard.press("PageDown");
    await expect.poll(() => pane.evaluate((node) => node.scrollTop)).toBeGreaterThan(300);
    // End reaches the loading threshold. Off-screen rows can change height as they come into view.
    await page.keyboard.press("End");
    await expect(workCount(page)).toHaveText("Showing 150 of 400");
    await page.keyboard.press("Home");
    await expect.poll(() => pane.evaluate((node) => node.scrollTop)).toBe(0);
    expect(await page.evaluate(() => scrollY)).toBe(pageY);
    // The details beside it fill the same height and scroll on their own.
    await first.click();
    const panel = page.getByRole("region", { name: "Compare three standing desks under $400" });
    await expect(panel).toBeVisible();
    // (The narrower list may wrap its filter bar; the pane then shortens to keep both on the screen.)
    const bottom = async (node: typeof pane) => Math.round(await node.evaluate((element) => element.getBoundingClientRect().bottom));
    await expect.poll(async () => (await bottom(panel)) - (await bottom(pane))).toBe(0);
    // Filter bar and pane together still fit the screen, less a margin.
    expect(await pane.evaluate((element) => Math.round(element.parentElement!.getBoundingClientRect().height))).toBeLessThanOrEqual(900 - 32);
    // A short list (the Turn log) opts out and stays page length.
    expect(await page.locator('[data-pane]:has([aria-label="Turns, newest first"])').evaluate((node) => getComputedStyle(node).overflowY)).toBe("visible");
    expect(problems).toEqual([]);
  });

  test("strip list on a phone: ten strips and See all, so what is below stays in reach", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const preview = page.locator("[data-preview]");
    await expect(preview.locator("[data-strip]")).toHaveCount(10);
    // The next section starts within a screen of the list's start: no scrolling through the list to reach it.
    const [listTop, nextTop] = [(await preview.boundingBox())!.y, (await page.getByRole("heading", { name: "Mock Turn log" }).boundingBox())!.y];
    expect(nextTop - listTop).toBeLessThan(viewports.phone.height);
    // A strip in the preview opens the bottom sheet, as anywhere on a phone.
    await preview.getByRole("button", { name: /^Sign in to the library site/ }).click();
    const sheet = page.getByRole("dialog", { name: "Sign in to the library site so I can renew the books" });
    await expect(sheet).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();

    // See all: the whole list as its own screen, the page under it left where it was.
    const seeAll = page.getByRole("button", { name: "See all (400)" });
    await seeAll.hover();
    const pageY = await page.evaluate(() => scrollY);
    expect(pageY).toBeGreaterThan(0);
    await seeAll.click();
    const view = page.getByRole("dialog", { name: "Tasks" });
    await expect(view).toBeVisible();
    await expect(view.getByRole("heading", { name: "Tasks" })).toBeFocused();
    await expect(workCount(page)).toHaveText("Showing 50 of 400");
    await expect(view.getByRole("searchbox", { name: "Filter tasks" })).toBeVisible();
    // It scrolls as a page would: loading, group headers under its header, back to top.
    await scrollWork(page);
    await expect(workCount(page)).toHaveText("Showing 100 of 400");
    const header = (await view.getByRole("button", { name: "Back", exact: true }).boundingBox())!;
    await scrollWork(page, 1);
    const month = view.getByRole("heading", { name: "This month" });
    await expect.poll(async () => Math.round((await month.boundingBox())!.y)).toBe(56);
    expect(header.y).toBeLessThan(56);
    // A strip here opens the bottom sheet over the full view; Esc closes it back to that strip.
    const strip = view.getByRole("button", { name: /^Book a table for four/ }).first();
    await strip.click();
    await expect(page.getByRole("dialog", { name: "Book a table for four on Friday" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog", { name: "Book a table for four on Friday" })).toBeHidden();
    await expect(view).toBeVisible();
    await expect(strip).toBeFocused();
    await scrollWork(page, 2.5);
    const top = view.getByRole("button", { name: "Back to the top of the list" });
    await expect(top).toBeVisible();
    await top.click();
    await expect.poll(() => view.evaluate((node) => node.scrollTop)).toBe(0);
    await expect(view.getByRole("button", { name: /^Compare three standing desks/ })).toBeFocused();
    // Back returns to the page where it was, with focus on See all; so does the back gesture.
    await view.getByRole("button", { name: "Back", exact: true }).click();
    await expect(view).toBeHidden();
    await expect(page).toHaveURL(/\/app\/gallery$/);
    await expect(seeAll).toBeFocused();
    expect(await page.evaluate(() => scrollY)).toBe(pageY);
    await seeAll.click();
    await expect(view).toBeVisible();
    await page.goBack();
    await expect(view).toBeHidden();
    await expect(page).toHaveURL(/\/app\/gallery$/);
    await expect(page.getByRole("heading", { level: 1, name: "Component library" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("strip list on a phone: a page that is only the list shows it whole, and the page scrolls", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/gallery");
    await page.getByRole("switch", { name: "Whole list on the page" }).click();
    await expect(page.locator("[data-preview]")).toHaveCount(0);
    expect(await workPane(page).evaluate((node) => getComputedStyle(node).overflowY)).toBe("visible");
    const height = await page.evaluate(() => document.documentElement.scrollHeight);
    await scrollWork(page);
    await expect(workCount(page)).toHaveText("Showing 100 of 400");
    expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeGreaterThan(height);
    // Group headers stick to the top of the screen; back to top returns to the list's start.
    await scrollWork(page, 2.5);
    await expect.poll(async () => Math.round((await page.getByRole("heading", { name: "This month" }).boundingBox())!.y)).toBe(0);
    await page.getByRole("button", { name: "Back to the top of the list" }).click();
    await expect(page.getByRole("group", { name: "Tasks, newest first" }).getByRole("button", { name: /^Compare three standing desks/ })).toBeFocused();
    expect(problems).toEqual([]);
  });

  test("strip list on a phone: details open in a bottom sheet that closes on Esc, back to the strip", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const strip = page.getByRole("group", { name: "Turns, newest first" }).getByRole("button", { name: /^Held back: the reply mentioned/ });
    await strip.click();
    const sheet = page.getByRole("dialog", { name: "Held back: the reply mentioned your DM" });
    await expect(sheet).toBeVisible();
    await expect(sheet.getByText("example/chat-large")).toBeVisible();
    // It slides up to sit on the bottom edge.
    await expect.poll(async () => Math.round(await sheet.evaluate((node) => node.getBoundingClientRect().bottom))).toBe(viewports.phone.height);
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
    await expect(strip).toBeFocused();
    expect(problems).toEqual([]);
  });

  test("icon buttons: the tooltip shows on focus without repeating the name, and a click still closes it", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const edit = page.getByRole("button", { name: "Edit reminder" });
    await edit.focus();
    const tip = page.locator("[data-slot=tooltip-content]").filter({ hasText: "Edit reminder" });
    await expect(tip).toBeVisible();
    // The tooltip only repeats the name, so it is not also the description.
    await expect(edit).not.toHaveAttribute("aria-describedby");
    // The tooltip's own click handler still runs beside the button's: a click closes it.
    await edit.hover();
    await expect(tip).toBeVisible();
    await edit.click();
    await expect(tip).toBeHidden();
    // The sidebar's logo button: its tooltip adds only the key, so it isn't a description either, and its click
    // closes the "Collapse" tooltip as it folds.
    const fold = page.getByRole("button", { name: "Collapse sidebar" });
    await fold.hover();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Collapse sidebar" })).toBeVisible();
    await expect(fold).not.toHaveAttribute("aria-describedby");
    await fold.click();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Collapse sidebar" })).toHaveCount(0);
    await page.mouse.move(900, 600);
    await page.getByRole("button", { name: "Expand sidebar" }).click();
    expect(problems).toEqual([]);
  });

  test("info glyph: a click pins it, a click elsewhere or Esc closes it", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const info = page.getByRole("button", { name: "About the leak check" });
    const text = page.getByText("Before a reply goes out, a second model reads it").first();
    await info.click();
    await expect(info).toHaveAttribute("aria-expanded", "true");
    await expect(text).toBeVisible();
    await page.mouse.move(5, 890);
    await expect(text).toBeVisible();
    await info.click();
    await expect(info).toHaveAttribute("aria-expanded", "false");
    // Pinned, a click anywhere else closes it; so does Esc.
    await info.click();
    await page.getByRole("heading", { name: "Component library" }).click();
    await expect(info).toHaveAttribute("aria-expanded", "false");
    await expect(text).toBeHidden();
    await info.click();
    await expect(text).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(info).toHaveAttribute("aria-expanded", "false");
    await expect(text).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("picker: filters, Esc restores the chosen label, and picking the chosen option keeps it", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const picker = page.getByRole("combobox", { name: "Chat" });
    await expect(picker).toHaveValue("All chats");
    await picker.click();
    await picker.fill("book");
    await expect(page.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Enter");
    await expect(picker).toHaveValue("Book club");
    const turns = page.getByRole("group", { name: "Turns, newest first" });
    await expect(turns.getByRole("listitem")).toHaveCount(2);
    // A half-typed filter left with Esc goes back to the chosen label.
    await picker.click();
    await picker.fill("we");
    await page.keyboard.press("Escape");
    await expect(page.getByRole("listbox")).toBeHidden();
    await expect(picker).toHaveValue("Book club");
    // Picking the chosen option again keeps it.
    await picker.click();
    await page.getByRole("option", { name: /Book club/ }).click();
    await expect(picker).toHaveValue("Book club");
    await expect(turns.getByRole("listitem")).toHaveCount(2);
    await picker.click();
    await page.getByRole("option", { name: /All chats/ }).click();
    await expect(turns.getByRole("listitem")).toHaveCount(6);
    expect(problems).toEqual([]);
  });

  test("Home shows the active provider budget notice", async ({ page }) => {
    const line = "OpenRouter's workspace budget ($0.50) is used up. Resets 25 Nov at 08:00 (Asia/Singapore).";
    await page.route("**/api/home", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), provider_budget: line } });
    });
    await page.goto("/app/today");
    await expect(page.getByText("Provider budget reached", { exact: true })).toBeVisible();
    await expect(page.getByText(line, { exact: true })).toBeVisible();
  });

  test("Home's vibe strip shows each pick's mood as text, and Add the moods writes once and clears the notice", async ({ page }) => {
    const problems = await watch(page);
    const now = new Date("2026-11-22T20:30:00Z");
    await page.clock.install({ time: new Date(now.getTime() - 60_000) });
    await page.clock.pauseAt(now);
    const notice = "Your Classic preset lists no moods, so Dom picks it when nothing else suits and now and then at random. One tap adds a moods line.";
    let added = 0;
    await page.route("**/api/home", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      if (!added) data.vibe.notice = notice;
      await route.fulfill({ response, json: data });
    });
    await page.route("**/api/presets/classic-moods", async (route) => {
      added += 1;
      await route.fulfill({ json: { message: "Added the moods to Classic." } });
    });
    for (const [layout, viewport] of Object.entries(viewports)) {
      added = 0;
      await page.setViewportSize(viewport);
      await page.goto("/app/today");
      const strip = page.getByRole("list", { name: /earlier vibe picks/ });
      await expect(strip.getByRole("listitem")).toHaveCount(5);
      await expect(strip.getByRole("listitem").first()).toContainText("sad");
      await expect(strip.getByRole("listitem").nth(1)).toContainText("switched");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
      const card = page.getByRole("region").filter({ has: strip });
      const glyph = card.getByRole("button", { name: "About Classic moods" });
      const tooltip = page.locator("[data-slot=tooltip-content]").filter({ hasText: notice });
      await expect(page.getByText(notice, { exact: true })).toBeHidden();
      await expect(card).toHaveScreenshot(`classic-moods-${layout}.png`);
      await page.mouse.move(0, 0);
      await glyph.click();
      await expect(tooltip).toBeVisible();
      await glyph.press("Escape");
      await page.clock.runFor(300); // The pointer is still on the glyph when its 250 ms hover delay elapses.
      await expect(tooltip).toBeHidden();
      await page.getByRole("button", { name: "Add the moods" }).click();
      await expect(page.getByRole("button", { name: "Add the moods" })).toHaveCount(0);
      await expect(glyph).toHaveCount(0);
      expect(added).toBe(1);
    }
    expect(problems).toEqual([]);
  });

  test("Chats previews sticker sets and removes just the confirmed set", async ({ page }) => {
    const problems = await watch(page);
    const original = await (await page.request.get("/api/chats")).json();
    const [cats, sky, plants] = original.stickers;
    const extra = "TinyComets_by_examplebot";
    const shareLink = `https://t.me/addstickers/${extra}`;
    const changes: { action: string; name: string }[] = [];
    await page.route("**/api/stickers", async (route) => {
      const change = route.request().postDataJSON();
      changes.push(change);
      const stickers = change.action === "remove" ? [cats, plants] : [cats, plants, extra];
      await route.fulfill({ json: { ...original, stickers, changed: true, message: "Sticker sets updated." } });
    });
    for (const [layout, viewport] of Object.entries(viewports)) {
      changes.length = 0;
      await page.setViewportSize(viewport);
      await page.goto("/app/chats");
      const card = page.getByRole("region", { name: "Sticker sets" });
      for (const name of [cats, sky]) {
        const image = card.getByRole("img", { name: `Preview of ${name}` });
        await expect(image).toBeVisible();
        await expect.poll(() => image.evaluate((node: HTMLImageElement) => node.naturalWidth)).toBeGreaterThan(0);
      }
      await expect(card.getByText("No preview yet")).toBeVisible();
      await expect(card).toHaveScreenshot(`sticker-sets-${layout}.png`);

      const input = card.getByRole("textbox", { name: "Set name or link" });
      await input.fill(shareLink);
      const remove = card.getByRole("button", { name: `Remove ${sky}`, exact: true });
      await remove.focus();
      await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: `Remove ${sky}` })).toBeVisible();
      await remove.click();
      const dialog = page.getByRole("alertdialog", { name: `Remove ${sky}?` });
      await dialog.getByRole("button", { name: "Keep it" }).click();
      await expect(dialog).toBeHidden();
      expect(changes).toEqual([]);

      const browse = card.getByRole("button", { name: `Browse ${sky}`, exact: true });
      await browse.click();
      const detail = page.getByRole("dialog", { name: sky, exact: true });
      await expect(detail.getByRole("listitem")).toHaveCount(6);
      await detail.getByRole("button", { name: "Remove set" }).click();
      await dialog.getByRole("button", { name: "Keep it" }).click();
      await expect(detail).toBeVisible();
      await detail.getByRole("button", { name: "Remove set" }).click();
      await dialog.getByRole("button", { name: "Remove set" }).click();
      await expect(detail).toBeHidden();
      await expect(remove).toHaveCount(0);
      await expect(card.getByRole("button", { name: `Browse ${cats}` })).toBeVisible();
      await expect(input).toHaveValue(shareLink);
      await card.getByRole("button", { name: "Add", exact: true }).click();
      await expect(input).toHaveValue("");
      expect(changes).toEqual([{ action: "remove", name: sky }, { action: "add", name: shareLink }]);
    }
    expect(problems).toEqual([]);
  });

  for (const [layout, viewport] of Object.entries(viewports)) {
    for (const colorScheme of ["light", "dark"] as const) {
      test(`Sticker set detail on ${layout} in ${colorScheme}`, async ({ page }) => {
        const problems = await watch(page);
        await page.setViewportSize(viewport);
        await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
        const [, sky] = (await (await page.request.get("/api/chats")).json()).stickers;
        const detailRequests: string[] = [];
        page.on("request", (request) => {
          if (request.url().includes("/api/stickers/sets/")) detailRequests.push(request.url());
        });
        await page.goto("/app/chats");
        const browse = page.getByRole("button", { name: `Browse ${sky}`, exact: true });
        await expect(browse).toBeVisible();
        expect(detailRequests).toEqual([]);
        await browse.click();
        const detail = page.getByRole("dialog", { name: sky, exact: true });
        await expect(detail.getByRole("heading", { name: sky })).toBeFocused();
        await expect(detail.getByRole("listitem")).toHaveCount(6);
        await expect(detail.getByText("A green star with a bright centre")).toBeVisible();
        await expect(detail.getByText("Not described yet")).toHaveCount(2);
        await expect(detail.getByRole("listitem").last()).toContainText("🌙");
        await expect(detail.getByRole("listitem").last().locator("img")).toHaveCount(0);
        await expect.poll(() => detail.locator("img").evaluateAll((images) =>
          images.filter((image) => (image as HTMLImageElement).naturalWidth > 0).length,
        )).toBe(5);
        await expect(detail).toHaveScreenshot(`sticker-set-detail-${layout}-${colorScheme}.png`);
        const axe = await new AxeBuilder({ page }).include("[data-dialog-content]").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        expect(axe.violations.map((issue) => issue.id)).toEqual([]);
        await detail.getByRole("button", { name: "Close sticker set" }).click();
        await expect(detail).toBeHidden();
        await expect(browse).toBeFocused();
        expect(problems).toEqual([]);
      });
    }
  }

  test("a server that doesn't say whether its model reasons gets no reasoning effort control", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Models" }).click();
    await page.getByRole("button", { name: "Edit Chat", exact: true }).click();
    await expect(page.getByLabel("Model ID").first()).toHaveValue("example/chat-model");
    // The home lab (first slot) lists IDs only: no menu, and the line says why. The fallback's list says its models reason.
    await expect(page.getByText("This server doesn't say whether this model reasons, so no effort is sent.")).toBeVisible();
    await expect(page.getByRole("combobox", { name: "Reasoning effort" })).toHaveCount(1);
    expect(problems).toEqual([]);
  });

  test("the SearXNG preset, which leaves the address to you, still names itself on the menu", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Providers" }).click();
    await page.getByRole("button", { name: "Add provider", exact: true }).first().click();
    const picker = page.getByRole("combobox", { name: "Start from a preset" });
    await expect(picker).toHaveText("Choose a provider");
    await picker.click();
    await page.getByRole("option", { name: /^SearXNG/ }).click();
    await expect(picker).toHaveText("SearXNG");
    await page.getByLabel("Base URL").fill("http://search.example.test:8080");
    await expect(picker).toHaveText("SearXNG");  // its own address keeps the preset's name
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    expect(problems).toEqual([]);
  });

  test("DeepSeek preset recommends ZDR and suggests a model for a chat role", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Providers" }).click();
    await page.getByRole("button", { name: "Add provider", exact: true }).first().click();
    await page.getByRole("combobox", { name: "Start from a preset" }).click();
    await page.getByRole("option", { name: "DeepSeek", exact: true }).click();
    await expect(page.getByLabel("Base URL")).toHaveValue("https://api.deepseek.com");
    await expect(page.locator("#provider-editor-key")).toHaveValue("DEEPSEEK_API_KEY");
    await expect(page.getByText(/Selecting this provider for a model role starts with deepseek-flash/)).toBeVisible();
    await expect(page.getByText(/DeepSeek keeps inputs in China.*Zero data retention is recommended/)).toBeVisible();
    await page.getByRole("button", { name: "Add provider", exact: true }).last().click();
    await expect(page.getByRole("status").filter({ hasText: "Provider saved." })).toBeVisible();
    await page.getByRole("tab", { name: "Models" }).click();
    await page.getByRole("button", { name: "Edit Chat" }).click();
    await page.getByRole("combobox", { name: "Provider", exact: true }).first().click();
    await page.getByRole("option", { name: "DeepSeek · OpenAI-compatible", exact: true }).click();
    await expect(page.getByLabel("Model ID").first()).toHaveValue("deepseek-flash");
    // Thinking stays off unless a DeepSeek level is chosen: low, high or max.
    await page.getByRole("combobox", { name: "Reasoning effort" }).first().click();
    await expect(page.getByRole("option")).toHaveText(["Thinking off (default)", "Low", "High", "Max"]);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tabpanel", { name: "Models" }).getByText(
      /DeepSeek keeps inputs in China.*Zero data retention is recommended/,
    )).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page.getByRole("tab", { name: "Providers" }).click();
    await page.getByRole("button", { name: "Remove DeepSeek", exact: true }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();
    await expect(page.getByRole("status").filter({ hasText: "DeepSeek removed." })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("select, dialog and tooltip open without CSP violations", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/gallery");
    const provider = page.getByRole("combobox", { name: "Provider" });
    await provider.click();
    await page.getByRole("option", { name: "OpenRouter" }).click();
    await expect(provider).toHaveText(/OpenRouter/);
    await page.getByRole("button", { name: "Delete reminders…" }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dialog).toBeHidden();
    const trigger = page.getByRole("button", { name: "Hover for a tooltip" });
    await trigger.hover();
    const tip = page.getByText("Tooltips position themselves under the CSP.");
    await expect(tip).toBeVisible();
    // Floating UI places it with CSSOM styles, which the CSP allows: it must sit right above its trigger.
    const [tipBox, triggerBox] = [await tip.boundingBox(), await trigger.boundingBox()];
    expect(Math.abs(tipBox!.y + tipBox!.height - triggerBox!.y)).toBeLessThan(24);
    expect(problems).toEqual([]);
  });

  test("settings: a switch saves at once, the leak check asks first, a provider test answers", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    const groups = page.getByRole("switch", { name: "Private replies in groups" });
    await expect(groups).toHaveAttribute("aria-checked", "false");
    await groups.click();
    await expect(groups).toHaveAttribute("aria-checked", "true");
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: on." })).toBeVisible();
    await page.reload();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    await expect(groups).toHaveAttribute("aria-checked", "true");
    await groups.click();
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: off." })).toBeVisible();

    // The leak check: turning it on is one click; turning it off waits for the confirm dialog.
    const leaks = page.getByRole("switch", { name: "Check replies for leaks" });
    await leaks.click();
    await expect(page.getByRole("status").filter({ hasText: "Check replies for leaks: on." })).toBeVisible();
    await leaks.click();
    const dialog = page.getByRole("alertdialog");
    await dialog.getByRole("button", { name: "Keep it on" }).click();
    await expect(leaks).toHaveAttribute("aria-checked", "true");
    await leaks.click();
    await dialog.getByRole("button", { name: "Turn off" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Check replies for leaks: off." })).toBeVisible();
    await expect(leaks).toHaveAttribute("aria-checked", "false");

    // The desktop step budget: out of range is refused before saving; a valid one saves and moves the revision.
    const steps = page.getByLabel("Step budget");
    const stepsForm = page.locator("form").filter({ has: steps });
    await steps.fill("500");
    await expect(page.getByText("Enter a whole number from 10 to 100.")).toBeVisible();
    await expect(stepsForm.getByRole("button", { name: "Save step budget" })).toBeDisabled();
    await steps.fill("40");
    await stepsForm.getByRole("button", { name: "Save step budget" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Desktop tasks now start with 40 steps." })).toBeVisible();
    await leaks.click();  // the next save uses the revision that one returned
    await expect(page.getByRole("status").filter({ hasText: "Check replies for leaks: on." })).toBeVisible();

    // A studio switch nothing can serve stays off and says what to set up; the profile photo needs the local studio.
    await expect(page.getByRole("switch", { name: "Match the Everywhere preset’s profile photo" })).toBeDisabled();
    await expect(page.getByText("Set up the local studio first", { exact: false })).toBeVisible();
    // The preview's video backup has no key value yet, so it can't serve the switch either.
    await expect(page.getByRole("switch", { name: "Send round video notes" })).toBeDisabled();
    await expect(page.getByText("Set up the studio or a video backup first.").first()).toBeVisible();
    await page.getByLabel("Change at most every").click();
    await page.getByRole("option", { name: "Month" }).click();
    await expect(page.getByRole("status").filter({ hasText: "changes at most every month" })).toBeVisible();

    await page.getByRole("tab", { name: "Models" }).click();
    await page.getByRole("button", { name: "Test Chat", exact: true }).click();
    await expect(page.getByText(/OK · \d+\.\d s/).first()).toBeVisible();
    // Every saved slot has its own Test, fallbacks included.
    await page.getByRole("button", { name: "Test Drafting fallback 1" }).click();
    await expect(page.getByText(/OK · \d+\.\d s/)).toHaveCount(2);

    // The editor opens on the saved chain and cancels without writing.
    await page.getByRole("button", { name: "Edit Drafting" }).click();
    await expect(page.getByLabel("Model ID").first()).toHaveValue("example/draft-model");
    await expect(page.getByText("drafts.example.net · EXAMPLE_DRAFTS_KEY")).toBeVisible();
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByRole("button", { name: "Edit Drafting" })).toBeEnabled();
    expect(problems).toEqual([]);
  });

  test("settings: media limits show what's left, save at once and refuse a bad number", async ({ page }) => {
    const problems = await watch(page);
    // Another client saves after the page loaded but before the limits load: the editor saves with the revision that
    // came with its limits, not the page's older one.
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let showRefreshedTotal = false;
    await page.route("**/api/studio/limits", async (route) => {
      if (route.request().method() === "GET") {
        await held;
        if (showRefreshedTotal) {
          showRefreshedTotal = false;
          const response = await route.fetch();
          const data = await response.json();
          // A changed standing identifies the rendered refresh without changing the limit being edited.
          data.owner.daily_left = 97;
          return route.fulfill({ response, json: data });
        }
      }
      await route.continue();
    });
    await page.goto("/app/system");
    await expect(page.getByRole("tab", { name: "Models" })).toBeVisible();
    const { revision } = await (await page.request.get("/api/permissions")).json();
    const interval = (await (await page.request.get("/api/permissions")).json()).profile_photo_every_days === 7 ? 14 : 7;
    const elsewhere = await page.request.post("/api/permissions/profile-interval", {
      headers: { Origin: `http://127.0.0.1:${PORT}` }, data: { revision, days: interval },
    });
    expect(elsewhere.status()).toBe(200);
    release();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    const limits = page.getByRole("region", { name: "Media limits" });
    // The preview sent a photo 14 minutes ago, inside the owner DM's 30-minute gap. Every studio switch is off there,
    // so the strip says so instead of when the gap ends.
    await expect(limits.getByRole("region", { name: "Left now in your DM" }).getByRole("listitem").filter({ hasText: "Photos" })).toHaveText(/Photos\s*1 used · \d+ left \(off\)/);
    // Global limits sit as one control per row: the daily limit, the local-studio switch, and one quiet status line.
    const global = limits.getByRole("group", { name: "Global limits" });
    await expect(global.getByRole("spinbutton", { name: "Global limit" })).toBeVisible();
    await expect(global.getByRole("switch", { name: "Local studio doesn't count toward it" })).not.toBeChecked();
    await expect(global.getByText(/Cloud media this month: \$\d+\.\d\d of \$5\.00/)).toBeVisible();
    await expect(limits.getByText("Media is off in your DM.")).toBeVisible();
    // Special videos are for the owner's DM only.
    await expect(limits.getByLabel("Special videos")).toHaveCount(1);
    // A gap for one kind sits behind a disclosure; the event days list below the limits.
    await limits.getByText("Gaps for one kind").first().click();
    await expect(limits.getByLabel("Voice gap").first()).toHaveValue("");
    await expect(page.getByRole("region", { name: "Event days" }).getByText("None yet.")).toBeVisible();
    const save = limits.getByRole("button", { name: "Save media limits" });
    await expect(save).toBeDisabled();
    async function saveMediaLimits() {
      // The previous save's toast can still be visible. Wait for this write before reloading the page.
      const [response] = await Promise.all([
        page.waitForResponse((r) => new URL(r.url()).pathname === "/api/studio/limits" && r.request().method() === "POST"),
        save.click(),
      ]);
      expect(response.status()).toBe(200);
      await expect(page.getByRole("status").filter({ hasText: "Media limits saved." })).toBeVisible();
    }

    // How readily Dom adds media: a segmented control that saves with the limits and applies at once.
    const readiness = limits.getByRole("group", { name: /How readily Dom adds media/ });
    await expect(readiness.getByRole("radio", { name: /^Sometimes/ })).toBeChecked();
    await readiness.getByText("Often", { exact: true }).click();
    await expect(save).toBeEnabled();
    await saveMediaLimits();
    await page.reload();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    await expect(readiness.getByRole("radio", { name: /^Often/ })).toBeChecked();
    await readiness.getByText("Sometimes", { exact: true }).click();
    await saveMediaLimits();
    await expect(readiness.getByRole("radio", { name: /^Sometimes/ })).toBeChecked();

    // Proactive media (on by default) and Local studio exemption (off by default): dashboard Switches that save at once.
    const proactiveSwitch = limits.getByRole("switch", { name: "Proactive media" });
    const localExemptSwitch = global.getByRole("switch", { name: "Local studio doesn't count toward it" });
    await expect(proactiveSwitch).toBeChecked();
    await expect(localExemptSwitch).not.toBeChecked();
    await proactiveSwitch.click();
    await localExemptSwitch.click();
    await expect(save).toBeEnabled();
    await saveMediaLimits();
    await page.reload();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    await expect(proactiveSwitch).not.toBeChecked();
    await expect(localExemptSwitch).toBeChecked();
    await proactiveSwitch.click();
    await localExemptSwitch.click();
    await saveMediaLimits();
    await expect(proactiveSwitch).toBeChecked();
    await expect(localExemptSwitch).not.toBeChecked();

    const gap = limits.getByRole("spinbutton", { name: "Gap" }).first();
    await gap.fill("10081");
    await expect(limits.getByText("The gap is at most 10080 minutes", { exact: false })).toBeVisible();
    await expect(save).toBeDisabled();
    await gap.fill("0");
    await limits.getByRole("combobox", { name: "Photos · Your DM: per day or per week" }).first().click();
    await page.getByRole("option", { name: "per week" }).click();
    await saveMediaLimits();
    await expect(limits.getByText("Media is off in your DM.")).toBeVisible();  // never "can go now" with nothing on
    await page.reload();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    await expect(gap).toHaveValue("0");
    await expect(limits.getByRole("combobox", { name: "Photos · Your DM: per day or per week" }).first()).toHaveText("per week");

    // Another save on the page moves the revision; the limits load again and still save after it. A half-typed
    // (empty) field survives that reload.
    await gap.fill("");
    const groups = page.getByRole("switch", { name: "Private replies in groups" });
    showRefreshedTotal = true;
    await groups.click();
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: on." })).toBeVisible();
    await expect(global.getByText(/97 left today across all chats/)).toBeVisible();
    await expect(gap).toHaveValue("");
    // Back as it was.
    await gap.fill("30");
    await limits.getByRole("combobox", { name: "Photos · Your DM: per day or per week" }).first().click();
    await page.getByRole("option", { name: "per day" }).click();
    await saveMediaLimits();
    await groups.click();
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: off." })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("settings: the phone's column picker in Media limits is not an edit", async ({ page }) => {
    const problems = await watch(page);
    await page.setViewportSize(viewports.phone);
    // After the first load, the limits come back with another daily total, as if another client saved them.
    let loads = 0;
    await page.route("**/api/studio/limits", async (route) => {
      if (route.request().method() !== "GET" || loads++ === 0) return route.continue();
      const response = await route.fetch();
      const data = await response.json();
      data.limits.daily = 99;
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    const limits = page.getByRole("region", { name: "Media limits" });
    const daily = limits.getByRole("spinbutton", { name: "Global limit" });
    await expect(daily).not.toHaveValue("99");
    await limits.getByRole("radiogroup", { name: "Limits for" }).getByText("Groups").click();
    await expect(limits.locator('[data-row="voice"] td[data-scope="group"]')).toBeVisible();
    await expect(limits.getByRole("button", { name: "Save media limits" })).toBeDisabled();
    // Another save on the page moves the revision: with no edit, the limits load again and show the new total.
    const groups = page.getByRole("switch", { name: "Private replies in groups" });
    await groups.click();
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: on." })).toBeVisible();
    await expect(daily).toHaveValue("99");
    await groups.click();
    await expect(page.getByRole("status").filter({ hasText: "Private replies in groups: off." })).toBeVisible();
    // That second save loads the limits once more: let the rewritten answer finish before the page closes.
    await page.unrouteAll({ behavior: "wait" });
    expect(problems).toEqual([]);
  });

  test("settings: providers are added, tested and removed; a role picks a model from the fetched list", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Providers" }).click();

    // Add: the save tests the provider by fetching its model list first.
    await page.getByRole("button", { name: "Add provider" }).click();
    await expect(page.locator("#provider-add-wait")).toHaveText("Finish editing the new provider first.");
    await page.getByLabel("Name", { exact: true }).fill("Attic");
    await page.getByLabel("Base URL").fill("http://attic:8000/v1");
    await page.getByRole("button", { name: "Add provider" }).last().click();
    await expect(page.getByRole("status").filter({ hasText: "Provider saved." })).toBeVisible();
    const attic = page.locator("[data-slot=card]").filter({ hasText: "Attic" });
    await expect(attic.getByText("Nothing yet")).toBeVisible();
    await attic.getByRole("button", { name: "Test Attic" }).click();
    await expect(attic.getByText("Lists 6 models")).toBeVisible();

    // A provider a role uses can't be removed: the dialog says which roles to change first.
    await page.getByRole("button", { name: "Edit homelab" }).first().click();
    await page.getByLabel("Name", { exact: true }).fill("Home lab");
    await page.getByRole("button", { name: "Save provider" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Provider saved." }).last()).toBeVisible();
    await page.getByRole("button", { name: "Remove Home lab" }).click();
    await expect(page.getByRole("alertdialog").getByText("Home lab is still in use")).toBeVisible();
    await page.getByRole("alertdialog").getByRole("button", { name: "OK" }).click();
    // An unused one goes after a confirm.
    await page.getByRole("button", { name: "Remove Spare box" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Spare box removed." })).toBeVisible();
    await expect(page.locator("[data-slot=card]").filter({ hasText: "Spare box" })).toHaveCount(0);

    // Models: the picker searches the provider's list; a reasoning model offers its own effort levels.
    await page.getByRole("tab", { name: "Models" }).click();
    // The backup that once was its own Fallback role is Chat's first fallback.
    await page.getByRole("button", { name: "Edit Chat" }).click();
    const model = page.getByLabel("Model ID").nth(1);
    await model.fill("large");
    const options = page.getByRole("listbox").getByRole("option");
    await expect(options).toHaveCount(1);
    await model.press("ArrowDown");
    await model.press("Enter");
    await expect(model).toHaveValue("example/chat-large");
    await page.getByLabel("Reasoning effort").first().click(); // the home lab (first slot) takes none
    await expect(page.getByRole("option", { name: "Xhigh" })).toBeVisible();
    await page.getByRole("option", { name: "High", exact: true }).click();
    await expect(page.getByText("Higher effort takes longer and costs more.").first()).toBeVisible();
    // Any ID can still be typed by hand.
    await model.fill("example/not-listed");
    await expect(options).toHaveCount(0);
    await model.fill("example/chat-large");
    await page.getByRole("button", { name: "Save chat" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Saved." }).last()).toBeVisible();
    await expect(page.getByText("llm.example.org · high effort")).toBeVisible();
    // A fallback's model and host sit on lines of their own; a host too long for the card ends in an ellipsis and its
    // tooltip holds the whole of it.
    const fallbackHost = page.getByRole("tabpanel", { name: "Models" }).locator('ol span[title="llm.example.org"]').first();
    await expect(fallbackHost).toHaveCSS("text-overflow", "ellipsis");

    // Move up: the first fallback becomes the primary, without opening the editor.
    await page.getByRole("button", { name: "Move up Chat fallback 1, making it the primary" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Chat: order saved." })).toBeVisible();

    // The studio's cloud backups reorder in place too, and are added, edited and removed here.
    await page.getByRole("button", { name: "Move up Voice notes backup 2" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Voice notes: order saved." })).toBeVisible();
    await page.getByRole("button", { name: "Add backup for video notes" }).click();
    await page.locator("#studio-video-editor-model").fill("heygen/heygen-avatar-6-turbo");
    // The key comes from the media provider the voice backups already use.
    await expect(page.getByRole("combobox", { name: "Media provider" })).toHaveText("OpenRouter media");
    await page.getByRole("button", { name: "Add backup", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: "Video notes: backup saved." })).toBeVisible();
    await page.getByRole("button", { name: "Move down Video notes backup 1" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Video notes: order saved." })).toBeVisible();
    await page.getByRole("button", { name: "Remove Video notes backup 2" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Video notes: backup removed." })).toBeVisible();
    await expect(page.getByText("heygen/heygen-avatar-6-turbo")).toBeVisible();

    // Triage is edited and tested like any role: it picks from OpenRouter's decision models, and its test is a real
    // decisions request.
    await page.getByRole("button", { name: "Edit Triage" }).click();
    await expect(page.getByRole("combobox", { name: "Provider", exact: true })).toHaveText("OpenRouter decisions · OpenRouter");
    const triageModel = page.getByLabel("Model ID").first();
    await triageModel.fill("flash");
    await expect(options).toHaveCount(1);
    await options.first().click();
    await expect(triageModel).toHaveValue("example/decider-flash:free");
    await expect(page.getByText("3 models · fetched")).toBeVisible();
    await page.getByRole("button", { name: "Save triage" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Saved." }).last()).toBeVisible();
    await page.getByRole("button", { name: "Test Triage", exact: true }).click();
    await expect(page.getByText("Decided: yes")).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("settings: speech-to-text is a provider card, the studio shows what is in use, triage takes a backup", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    // Models: no separate Fallback job; the studio's local server sits above its cloud backups.
    await expect(page.getByRole("button", { name: "Edit Fallback" })).toHaveCount(0);
    const voice = page.getByRole("tabpanel", { name: "Models" }).locator("[data-slot=card]").filter({ hasText: "Speaks Dom's voice notes." });
    await expect(voice.getByText("Local studio")).toBeVisible();
    await expect(voice.locator("[data-studio-state]")).toHaveAttribute("data-studio-state", "off");
    await expect(voice.getByText("If it fails")).toBeVisible();
    // Triage offers Add fallback like any job.
    await page.getByRole("button", { name: "Edit Triage" }).click();
    await expect(page.getByRole("button", { name: "Add fallback" })).toBeEnabled();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // Providers: speech-to-text is a card with Edit and Test, edited in place like a provider.
    await page.getByRole("tab", { name: "Providers" }).click();
    const stt = page.getByRole("tabpanel", { name: "Providers" }).locator("[data-slot=card]").filter({ hasText: "Speech-to-text" }).first();
    await expect(stt.getByText("http://speechbox:8000/v1 · example/whisper-turbo")).toBeVisible();
    await stt.getByRole("button", { name: /^Edit speech-to-text/ }).click();
    await expect(page.locator("#provider-add-wait")).toHaveText("Finish editing speech-to-text first.");
    await page.getByLabel("Model ID").fill("example/whisper-large");
    await page.getByRole("button", { name: "Save speech-to-text" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Speech-to-text saved." })).toBeVisible();
    await expect(page.getByText("http://speechbox:8000/v1 · example/whisper-large")).toBeVisible();
    await expect(page.getByRole("button", { name: "Add provider", exact: true })).toBeEnabled();
    // Back as it was.
    await page.getByRole("button", { name: /^Edit speech-to-text/ }).click();
    await page.getByLabel("Model ID").fill("example/whisper-turbo");
    await page.getByRole("button", { name: "Save speech-to-text" }).click();
    await expect(page.getByText("http://speechbox:8000/v1 · example/whisper-turbo")).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("chats: send Dom to sleep and wake him, move a slider, reset it, all through confirmed writes", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/chats");
    await page.getByRole("button", { name: "Send Dom to sleep in Your DM" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Dom is asleep in Your DM" })).toBeVisible();
    await page.getByRole("button", { name: "Wake Dom in Your DM" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Dom is up in Your DM" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Send Dom to sleep in Your DM" })).toBeVisible();

    // A slider saves when it is released; the keyboard commits each step.
    await page.getByRole("button", { name: "Personality" }).first().click();
    const humor = page.getByRole("slider", { name: /Humor/ }).first();
    await humor.focus();
    await page.keyboard.press("ArrowRight");
    await expect(page.getByRole("status").filter({ hasText: /Traits for .*humor/ })).toBeVisible();
    await expect(page.getByText("(custom)")).toBeVisible();
    await page.getByRole("list", { name: "Chats" }).getByRole("button", { name: "Reset to default" }).click();
    const dialog = page.getByRole("alertdialog");
    await dialog.getByRole("button", { name: "Keep my changes" }).click();
    await expect(page.getByText("(custom)")).toBeVisible();
    await page.getByRole("list", { name: "Chats" }).getByRole("button", { name: "Reset to default" }).click();
    await dialog.getByRole("button", { name: "Reset to default" }).click();
    await expect(page.getByRole("status").filter({ hasText: "reset to default" })).toBeVisible();
    await expect(page.getByText("(custom)")).toBeHidden();

    // The everywhere preset and a chat's own preset.
    await page.getByRole("button", { name: "Smooth", exact: true }).first().click();
    await expect(page.getByRole("status").filter({ hasText: "Smooth" })).toBeVisible();
    await page.getByRole("button", { name: "Same as everywhere" }).first().click();
    await expect(page.getByRole("status").filter({ hasText: "Preset for" })).toBeVisible();

    // Leaving a group asks first.
    await page.getByRole("button", { name: "Leave Weekend crew" }).click();
    await dialog.getByRole("button", { name: "Stay" }).click();
    await expect(dialog).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("sidebar: folds to a rail and back by button and by [, remembers it, and ignores [ in a text field", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/work/reminders");
    const fold = page.getByRole("button", { name: "Collapse sidebar" });
    await expect(fold).toHaveAttribute("aria-expanded", "true");
    const main = page.locator("#main");
    const wide = (await main.boundingBox())!.x;
    await fold.click();
    const unfold = page.getByRole("button", { name: "Expand sidebar" });
    await expect(unfold).toHaveAttribute("aria-expanded", "false");
    const reminders = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Today", exact: true });
    await expect(reminders).toHaveAttribute("aria-current", "location");
    // The page takes the room back: wait for the columns to settle.
    let folded = -1;
    await expect
      .poll(async () => {
        const x = (await main.boundingBox())!.x;
        const settled = x === folded && x < wide;
        folded = x;
        return settled;
      })
      .toBe(true);
    // Keyboard focus on a rail icon shows its label as a tooltip.
    await page.mouse.move(900, 600);
    await reminders.focus();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Today" })).toBeVisible();
    // A resting mouse opens the rail for a look, over the page: the page keeps its width and the labels show.
    await reminders.hover();
    await expect(page.locator("aside[data-peek]")).toBeVisible();
    await expect(page.getByRole("navigation", { name: "Main" }).getByText("Today", { exact: true })).toBeVisible();
    expect(Math.round((await main.boundingBox())!.x)).toBe(Math.round(folded));
    // The logo spot is the fold button: on a peek it pins the sidebar open.
    await page.getByRole("button", { name: "Expand sidebar" }).click();
    await expect(page.getByRole("button", { name: "Collapse sidebar" })).toHaveAttribute("aria-expanded", "true");
    await expect(page.locator("aside[data-peek]")).toHaveCount(0);
    await expect.poll(async () => Math.round((await main.boundingBox())!.x)).toBe(Math.round(wide));
    await page.mouse.move(900, 600);
    await page.getByRole("button", { name: "Collapse sidebar" }).click();
    await page.mouse.move(900, 600);
    await expect(page.locator("aside[data-peek]")).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole("button", { name: "Expand sidebar" })).toBeVisible();
    // "[" folds and unfolds, except while a text field has the key.
    await page.getByRole("heading", { level: 1 }).click();
    await page.keyboard.press("[");
    await expect(page.getByRole("button", { name: "Collapse sidebar" })).toBeVisible();
    await page.getByRole("searchbox").first().fill("");
    await page.getByRole("searchbox").first().press("[");
    await expect(page.getByRole("button", { name: "Collapse sidebar" })).toBeVisible();
    await expect(page.getByRole("searchbox").first()).toHaveValue("[");
    // "[" on a focused sidebar link keeps focus on that destination in the other layout.
    const nav = page.getByRole("navigation", { name: "Main" });
    await nav.getByRole("link", { name: "Today", exact: true }).focus();
    await page.keyboard.press("[");
    await expect(nav.getByRole("link", { name: "Today", exact: true })).toBeFocused();
    await page.keyboard.press("[");
    await expect(nav.getByRole("link", { name: "Today", exact: true })).toBeFocused();
    expect(problems).toEqual([]);
  });

  test("memory: a file previews as markdown, unsaved edits survive switching tabs, raw HTML stays text", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory?file=SOUL.md");
    await page.getByRole("tab", { name: "Edit" }).click();
    const editor = page.getByRole("textbox", { name: "SOUL.md" });
    const original = await editor.inputValue();
    await editor.fill(original + "\n<img src=x onerror=alert(1)> [bad](javascript:alert(1)) [good](https://example.org/a)\n");
    await page.getByRole("tab", { name: "Preview" }).click();
    const preview = page.getByRole("tabpanel");
    await expect(preview.getByRole("heading", { name: "How he talks" })).toBeVisible();
    await expect(preview.getByText("<img src=x onerror=alert(1)>")).toBeVisible();
    await expect(preview.locator("img")).toHaveCount(0);
    await expect(preview.getByRole("link", { name: "bad" })).toHaveCount(0);
    await expect(preview.getByRole("link", { name: "good" })).toHaveAttribute("rel", "noopener noreferrer");
    await expect(page.getByText("Showing your unsaved edits.")).toBeVisible();
    await page.getByRole("tab", { name: "Edit" }).click();
    await expect(page.getByRole("textbox", { name: "SOUL.md" })).toHaveValue(/javascript:alert/);
    await page.getByRole("button", { name: "Discard", exact: true }).click();
    // Dom's own files open as a rendered page.
    await page.getByRole("button", { name: "HABITS.md" }).click();
    await expect(page.getByRole("tab", { name: "Preview" })).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("tab", { name: "Source" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("memory: entity tags read as chips, and an open file stays in view beside a long list", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory?file=memory/people/4002.md");
    const preview = page.getByRole("tabpanel");
    await expect(preview.getByText("about: Alex", { exact: true })).toBeVisible();
    await expect(preview.getByText("about: the coast", { exact: true })).toBeVisible();
    await expect(preview).not.toContainText("{entities");
    // The file API's `entities` map names them when it is sent.
    await page.route("**/api/memory/file?*", async (route) => {
      const json = await (await route.fetch()).json();
      await route.fulfill({ json: { ...json, entities: { "person:4002": "Alex Example", "place:the-coast": "The coast" } } });
    });
    await page.reload();
    await expect(page.getByRole("tabpanel").getByText("about: Alex Example", { exact: true })).toBeVisible();
    await expect(page.getByRole("tabpanel").getByText("about: The coast", { exact: true })).toBeVisible();
    await page.unroute("**/api/memory/file?*");
    // Desktop: once the header has scrolled away, the list and the open file are each bound to the viewport and
    // scroll on their own; before that the page scrolls first.
    const list = page.getByRole("navigation", { name: "Memory files" });
    expect(await list.evaluate((node) => getComputedStyle(node).overflowY)).toBe("hidden");
    await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
    await expect.poll(() => list.evaluate((node) => getComputedStyle(node).overflowY)).toBe("auto");
    const bound = await list.evaluate((node) => node.getBoundingClientRect().height);
    expect(bound).toBeLessThanOrEqual(page.viewportSize()!.height);
    // Phone: the list is a page of its own; a file opened from far down it comes into view at the top.
    await page.setViewportSize(viewports.phone);
    await page.goto("/app/memory");
    const last = page.getByRole("navigation", { name: "Memory files" }).getByRole("button").last();
    await last.scrollIntoViewIfNeeded();
    expect(await page.evaluate(() => scrollY)).toBeGreaterThan(0);
    await last.click();
    await expect(page.getByRole("button", { name: "Files", exact: true })).toBeInViewport();
    expect(problems).toEqual([]);
  });

  test("memory: a person's preferred name is set from the open note, with a refusal shown beside the field", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory?file=memory/people/4002.md");
    await page.getByRole("button", { name: "Preferred name", exact: true }).click();
    const name = page.getByRole("textbox", { name: "Preferred name" });
    await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled(); // nothing changed yet
    await name.fill("Lex");
    // A refusal is shown where the owner typed it; the form stays open to try another.
    await page.route("**/api/memory/preferred-name", (route) => route.fulfill({ status: 422, json: { detail: "A preferred name is 1 to 40 characters on one line, without { } or < >." } }));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByRole("alert").filter({ hasText: "1 to 40 characters" })).toBeVisible();
    await expect(name).toHaveValue("Lex");
    // The next try goes through; the profile's ID goes with it, never a path.
    let body: unknown;
    await page.unroute("**/api/memory/preferred-name");
    await page.route("**/api/memory/preferred-name", async (route) => {
      body = route.request().postDataJSON();
      await route.fulfill({ json: { message: "Now called Lex.", name: "Lex" } });
    });
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByRole("button", { name: "Preferred name", exact: true })).toBeVisible();
    expect(body).toEqual({ person: 4002, name: "Lex" });
    expect(problems).toEqual([]);
  });

  test("memory: a preferred name can't be saved over an unsaved note draft", async ({ page }) => {
    await page.goto("/app/memory?file=memory/people/4002.md");
    await page.getByRole("button", { name: "Preferred name", exact: true }).click();
    await page.getByRole("textbox", { name: "Preferred name" }).fill("Lex");
    await page.getByRole("tab", { name: "Edit" }).click();
    const editor = page.locator("textarea").first();
    await editor.fill((await editor.inputValue()) + "- a line not saved yet\n");
    await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
    await expect(page.getByText("Save or discard the note's changes first.")).toBeVisible();
    await expect(editor).toHaveValue(/a line not saved yet/);
  });

  test("memory: the soul conversation files Dom's edit, which is rejected in place", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory");
    await page.getByRole("button", { name: "Talk to Dom about his soul" }).click();
    await expect(page.getByRole("complementary", { name: "SOUL.md" }).getByRole("heading", { name: "How he talks" })).toBeVisible();
    // A failure shows on the message itself, with Retry; the retry then goes through to Dom.
    await page.route("**/api/memory/soul", (route) => route.fulfill({ status: 422, json: { detail: "Couldn't get a reply from Dom. Try again." } }));
    await page.getByRole("textbox", { name: "Message to Dom" }).fill("Would you mention board games?");
    await page.getByRole("button", { name: "Send to Dom" }).click();
    const log = page.getByRole("list", { name: "Conversation" });
    await expect(log.getByRole("alert").filter({ hasText: "Couldn't get a reply from Dom. Try again." })).toBeVisible();
    await page.unroute("**/api/memory/soul");
    await log.getByRole("button", { name: "Retry" }).click();
    await expect(log.getByText("Would you mention board games?")).toBeVisible();
    await expect(log.getByText("Proposed change to SOUL.md")).toBeVisible();
    // A few words added to a line: the line once, with them underlined.
    await expect(log.getByRole("group", { name: "Proposed changes" }).locator("p")).toContainText("Dom likes quiet evenings");
    await expect(log.getByRole("group", { name: "Proposed changes" }).locator("ins")).toContainText("and the odd board game");
    await log.getByRole("button", { name: "Reject" }).click();
    await expect(log.getByText("Rejected.")).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toBeEnabled();
    await page.getByRole("button", { name: "New conversation" }).click();
    await expect(log.getByText("Would you mention board games?")).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("memory: edit and save a file, a dirty draft asks before leaving, a waiting edit can be approved", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory");
    await page.getByRole("tab", { name: "Edit" }).click();
    const editor = page.getByRole("textbox", { name: "MEMORY.md" });
    await expect(editor).toHaveValue(/Travel notes/);
    const original = await editor.inputValue();
    await editor.fill(original + "- Prefers aisle seats.\n");
    const save = page.getByRole("button", { name: "Save changes" });
    await save.click();
    await expect(page.getByRole("status").filter({ hasText: "Saved MEMORY.md." })).toBeVisible();
    await page.reload();
    await page.getByRole("tab", { name: "Edit" }).click();
    await expect(page.getByRole("textbox", { name: "MEMORY.md" })).toHaveValue(/aisle seats/);

    // Unsaved edits ask before another file opens.
    await page.getByRole("textbox", { name: "MEMORY.md" }).fill("scratch");
    await page.getByRole("button", { name: "river", exact: true }).click();
    const dialog = page.getByRole("alertdialog");
    await dialog.getByRole("button", { name: "Keep editing" }).click();
    await expect(page.getByRole("textbox", { name: "MEMORY.md" })).toHaveValue("scratch");
    await page.getByRole("button", { name: "river", exact: true }).click();
    await dialog.getByRole("button", { name: "Discard changes" }).click();
    await expect(page.getByRole("tabpanel")).toContainText("River prefers the early train.");

    // Put MEMORY.md back as it was.
    await page.getByRole("button", { name: "MEMORY.md", exact: true }).click();
    await page.getByRole("tab", { name: "Edit" }).click();
    await page.getByRole("textbox", { name: "MEMORY.md" }).fill(original);
    await save.click();
    await expect(page.getByRole("status").filter({ hasText: "Saved MEMORY.md." })).toBeVisible();

    // The private files are listed apart.
    await expect(page.getByRole("heading", { name: "Only in your DM" })).toBeVisible();
    // Reject on an import, in Review, waits for its confirm dialog.
    await page.getByRole("link", { name: /^Review/ }).click();
    await expect(page.getByRole("heading", { name: "Waiting for you" })).toBeVisible();
    await page.getByRole("button", { name: "Reject all" }).click();
    await dialog.getByRole("button", { name: "Keep them" }).click();
    await expect(dialog).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("memory: Notes holds the notes, the Review tab holds what waits for you and counts it, and a link to a card opens it there", async ({ page }) => {
    const problems = await watch(page);
    const index = await (await page.request.get("/api/memory")).json();
    const needs =
      index.imports.length + index.edits.length + index.organizing_disputed.length + (index.organizing_stuck ? 1 : 0) +
      index.organizing_full.length + (index.doctor.needs_look?.length ?? 0);
    expect(needs).toBeGreaterThan(1);
    const review = page.getByRole("link", { name: `Review ${needs} need you` });

    // The page opens on Notes: no review cards, no health card, and the Review tab says how many need you.
    await page.goto("/app/memory");
    await expect(page.getByRole("navigation", { name: "Library pages" }).getByRole("link", { name: "Memory" })).toHaveAttribute("aria-current", "page");
    await expect(review).toBeVisible();
    await expect(page.getByRole("heading", { name: "Waiting for you" })).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Memory health" })).toHaveCount(0);
    await expect(page.getByRole("navigation", { name: "Memory files" })).toBeVisible();

    // Review holds them, and the badge is on the other Memory pages too.
    await review.click();
    await expect(page).toHaveURL(/\/app\/memory\/review$/);
    await expect(page.getByRole("heading", { name: "Waiting for you" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Memory health" })).toBeVisible();
    await expect(page.getByRole("navigation", { name: "Memory files" })).toHaveCount(0);
    await page.goto("/app/memory/world");
    await expect(review).toBeVisible();

    // A link to a review card from before the tab existed (?proposal= on the Memory address) lands on Review at that card.
    const edit = index.edits[0];
    await page.goto(`/app/memory?proposal=${edit.id}`);
    await expect(page).toHaveURL(new RegExp(`/app/memory/review\\?proposal=${edit.id}$`));
    await expect(page.locator(`#waiting-proposal-${edit.id}`)).toBeFocused();
    // One already decided says so, quietly.
    await page.goto("/app/memory/review?proposal=e000000000000000");
    await expect(page.getByRole("status").filter({ hasText: "already decided" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("world: the sheet edits and saves, a place is added, a photo is set and removed", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory/world");
    await expect(page.getByRole("heading", { name: "World", level: 1 })).toBeVisible();
    await expect(page.getByText("Dom last changed it on 18 November 2026: He took up climbing")).toBeVisible();
    await expect(page.getByRole("img", { name: "Reference photo of the harbour cafe" })).toBeVisible();

    await page.getByRole("button", { name: "Edit sheet" }).click();
    const editor = page.getByRole("textbox", { name: "Life sheet, as text" });
    const original = await editor.inputValue();
    // The counter leaves tags out, as the server's limit does: "- Tagged line" and a line break are 14 characters.
    await editor.fill("- Tagged line {any} {chat -1001} {core owner 2026-11-20: why}\n");
    await expect(page.getByText(/^14 of [\d,]+ characters, not counting tags\.$/)).toBeVisible();
    await editor.fill(original + "- Plays chess online\n");
    await page.getByRole("button", { name: "Save sheet" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Saved the sheet." })).toBeVisible();
    await expect(page.getByText("Plays chess online")).toBeVisible();
    await page.getByRole("button", { name: "Edit sheet" }).click();
    await page.getByRole("textbox", { name: "Life sheet, as text" }).fill(original);
    await page.getByRole("button", { name: "Save sheet" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Saved the sheet." })).toBeVisible();

    // Adding a place is answered from a canned world, so the preview keeps its places for the other screens.
    await page.route("**/api/world/place", async (route) => {
      const world = await (await page.request.get("/api/world")).json();
      world.places.push({ slug: "the-blue-door-gym", name: "the blue door gym", note: "Small climbing gym, open late", photo: false });
      await route.fulfill({ json: world });
    });
    await page.getByLabel("Place name").fill("The Blue-Door Gym");
    await page.getByLabel("One line about it").fill("Small climbing gym, open late");
    await page.getByRole("button", { name: "Add place" }).click();
    await expect(page.getByRole("heading", { name: "the blue door gym" })).toBeVisible();
    await page.unroute("**/api/world/place");

    // A photo goes onto a place that has none, then comes off again.
    const photo = await page.request.get("/api/world/places/the-harbour-cafe/photo");
    const picture = await photo.body();
    await page.getByLabel("Add the photo of the bakery").setInputFiles({ name: "bakery.jpg", mimeType: "image/jpeg", buffer: picture });
    await expect(page.getByRole("img", { name: "Reference photo of the bakery" })).toBeVisible();
    await page.getByRole("button", { name: "Remove the photo of the bakery" }).click();
    await expect(page.getByRole("img", { name: "Reference photo of the bakery" })).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("work: a handoff answers, destructive actions ask first, a skill retires and comes back", async ({ page }) => {
    const problems = await watch(page);
    const dialog = page.getByRole("alertdialog");
    const ids = await seeded(page);

    // The preview's handoff has no live worker behind it, so Dom says it already ended: a refusal, not a change.
    await page.goto("/app/work");
    await expect(page.getByText("Dom needs you to log in: Sign in to continue.")).toBeVisible();
    await expect(page.getByRole("link", { name: "Open live viewer" })).toHaveAttribute("href", "/desktop/vnc/index.html");
    await page.getByRole("button", { name: "I'm done, resume Dom" }).click();
    await expect(page.getByRole("status").filter({ hasText: "The handoff has already ended." })).toBeVisible();
    // One list holds both kinds; a finished task's row menu and its details' Delete both ask first.
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    await list.getByRole("button", { name: `Actions for desktop task ${ids.desk}` }).click();
    await page.getByRole("menuitem", { name: "Delete task" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toBeHidden();
    await list.getByRole("button", { name: /^Look up opening hours for the library/ }).click();
    const panel = page.getByRole("region", { name: "Look up opening hours for the library", exact: true });
    await expect(panel.getByText("Result, as the web gave it (not checked)")).toBeVisible();
    await panel.getByRole("button", { name: "Delete task" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();

    // Dom's own work: a planned task cancels from its details, a finished one shows its screenshot.
    await list.getByRole("button", { name: /^Read about slow-travel itineraries/ }).click();
    await page.getByRole("region", { name: "Read about slow-travel itineraries" }).getByRole("button", { name: "Cancel task" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await list.getByRole("button", { name: `Actions for own work task ${ids.own}` }).click();
    await page.getByRole("menuitem", { name: "Delete task" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await list.getByRole("button", { name: /^Check the weather page for Saturday/ }).click();
    const shot = page.getByRole("img", { name: `Screenshot weather.png from task ${ids.own}` });
    await expect(shot).toBeVisible();
    await expect.poll(() => shot.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);

    await page.goto("/app/work/own-work");
    await page.getByRole("button", { name: "Retire trip-notes" }).click();
    await dialog.getByRole("button", { name: "Retire skill" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Retired skill trip-notes." })).toBeVisible();
    await page.getByRole("button", { name: "Restore trip-notes" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Restored skill trip-notes." })).toBeVisible();
    await expect(page.getByRole("button", { name: "Retire trip-notes" })).toBeVisible();

    await page.goto("/app/work/reminders");
    await page.getByRole("button", { name: "Delete reminder Pack a charger" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await page.getByRole("button", { name: "Cancel reminder Pack a charger" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(page.getByText("Pack a charger")).toBeVisible();
    // Bulk: pick two, one confirm cancels both.
    await page.getByRole("checkbox", { name: "Select reminder Water the plants" }).click();
    await page.getByRole("checkbox", { name: "Select reminder Check train times for Saturday" }).click();
    await expect(page.getByText("2 selected")).toBeVisible();
    await page.getByRole("button", { name: "Cancel 2 reminders selected" }).click();
    await expect(dialog.getByText("Cancel 2 reminders?")).toBeVisible();
    await dialog.getByRole("button", { name: "Cancel reminders" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Cancelled 2 reminders." })).toBeVisible();
    await expect(page.getByText("None selected")).toBeVisible();

    await page.goto("/app/work/briefs");
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.getByRole("button", { name: "Copy Wake groups gently" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Brief copied." })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toContain("Wake groups gently");
    expect(problems).toEqual([]);
  });

  test("system: a plugin is reviewed before it is approved, panels load as text, waiting items are decided", async ({ page }) => {
    const problems = await watch(page);
    const dialog = page.getByRole("alertdialog");

    // The approved plugin's panel loads by itself and shows only text.
    await page.goto("/app/system/plugins");
    await expect(page.getByText("Two day trips are planned.")).toBeVisible();
    await expect(page.getByRole("cell", { name: "1 h 20 min" })).toBeVisible();
    await page.getByRole("button", { name: "Refresh On the calendar" }).click();
    await page.getByRole("button", { name: "Retire wall_calendar" }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toBeHidden();

    // The review shows the code and the notices; Approve appears only after "I've read this code".
    await page.getByRole("link", { name: "Review code of trip_planner" }).click();
    await expect(page.getByText("def plan(a, b):")).toBeVisible();
    await expect(page.getByText(/can reach the internet/)).toBeVisible();
    await page.getByText(/Test run passed/).click();
    await expect(page.getByText(/Plugin said: .Planned 2 trips/)).toBeVisible();
    await expect(page.getByRole("button", { name: "Approve" })).toBeHidden();
    await page.getByRole("button", { name: "I've read this code" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Review recorded." })).toBeVisible();
    await expect(page.getByRole("button", { name: "Approve" })).toBeVisible();
    await expect(page.getByRole("button", { name: "I've read this code" })).toBeHidden();
    await page.getByRole("button", { name: "Delete", exact: true }).click();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toBeHidden();

    // Waiting for you: every kind has its card, a decision writes through, Reject all on an import asks first.
    await page.goto("/app/waiting");
    await expect(page.getByText("Book swap")).toBeVisible();
    await expect(page.getByText("Leak score 0/3")).toBeVisible();
    await expect(page.getByRole("link", { name: "Review code" })).toHaveAttribute("href", /\/app\/system\/plugins\/trip_planner\//);
    await page.getByRole("button", { name: "Ignore" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Ignored" })).toBeVisible();
    await page.getByRole("button", { name: "Reject all" }).click();
    await dialog.getByRole("button", { name: "Keep them" }).click();
    await expect(dialog).toBeHidden();
    // The oldest memory edit (later tests count on the soul edit still waiting).
    await page.getByRole("group", { name: "memory/MEMORY.md" }).getByRole("button", { name: /^Reject #/ }).first().click();
    await expect(page.getByRole("status").filter({ hasText: "Rejected" })).toBeVisible();
    await page.getByText(/Settled \(/).click();
    await page.getByRole("button", { name: /Delete settled proposal/ }).first().click();
    await dialog.getByRole("button", { name: "Keep it" }).click();

    // The turn log filters by chat with the app's own picker.
    await page.goto("/app/system/turns");
    await expect(page.getByRole("button", { name: /^Held back: leak check/ })).toBeVisible();
    await page.getByRole("combobox", { name: "Chat" }).fill("Week");
    await page.getByRole("option", { name: "Weekend crew" }).click();
    await expect(page).toHaveURL(/\?chat=-4001$/);
    await expect(page.getByRole("button", { name: /^Held back: leak check/ })).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("w8: turns with repeated steps render, a chat links to its turns, segments and plugins answer", async ({ page }) => {
    const problems = await watch(page);
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const dialog = page.getByRole("alertdialog");

    // A turn that searched twice renders (it threw each_key_duplicate and left the log empty).
    await page.goto("/app/system/turns");
    const turns = page.getByRole("group", { name: "Turns, newest first" });
    await expect(turns.getByRole("button")).not.toHaveCount(0);
    await turns.getByRole("button", { name: /^Replied in 1 bubble.*Your DM/ }).click();
    const twice = page.getByRole("region", { name: "Replied in 1 bubble in Your DM" });
    // Both searches are tools of the turn (and one shows again among the stages).
    await expect(twice.locator("dd").getByText("Search", { exact: true })).toHaveCount(2);
    await expect(twice.getByText("Prompt fingerprint").first()).toBeVisible();

    // A chat's messages link to the turn log filtered to that chat, which reads the chat from the address.
    await page.goto("/app/chats");
    await page.getByRole("button", { name: "Messages in Weekend crew" }).click();
    await expect(page.getByRole("button", { name: "About these messages" })).toBeVisible();
    await page.getByRole("link", { name: "Turn log for this chat" }).click();
    await expect(page).toHaveURL(/\/app\/system\/turns\?chat=-4001$/);
    await expect(page.getByRole("combobox", { name: "Chat" })).toHaveValue("Weekend crew");
    await expect(page.getByRole("button", { name: /^Held back: leak check/ })).toBeHidden();

    // A group shows what it has used and has left of media, against the group limits.
    await page.goto("/app/chats");
    await page.getByRole("button", { name: "Media used and left in Weekend crew" }).click();
    const crewMedia = page.getByRole("region", { name: "Media used and left in Weekend crew" });
    await expect(crewMedia.getByRole("listitem").filter({ hasText: "Voice notes" })).toHaveText(/Voice notes\s*\d+ used this day · \d+ left/);

    // A usage segment shows its breakdown on click and from the keyboard.
    await page.goto("/app/system/usage");
    const segment = page.getByRole("button", { name: /Replies: ≈?\$/ }).last();
    await segment.focus();
    // A figure that includes a guessed cost wears a ≈ that says why.
    await expect(page.locator("abbr[title^='Estimated']").first()).toBeVisible();
    await page.keyboard.press("Enter");
    const detail = page.getByRole("region", { name: "Segment breakdown" });
    await expect(detail.getByRole("rowheader", { name: "example/chat-model" })).toBeVisible();
    await expect(detail.getByText(/tokens/)).toBeVisible();
    await page.keyboard.press("Enter");
    await expect(detail).toBeHidden();

    // A rejected plugin says so and goes back to review only through its confirm dialog.
    await page.goto("/app/system/plugins");
    await expect(page.getByText("Rejected", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Review tide_times again" }).click();
    await dialog.getByRole("button", { name: "Leave it off" }).click();
    await expect(page.getByRole("button", { name: "Review tide_times again" })).toBeVisible();
    await page.getByRole("button", { name: "Review tide_times again" }).click();
    await dialog.getByRole("button", { name: "Review again" }).click();
    await expect(page.getByRole("status").filter({ hasText: "tide_times is waiting for your review again." })).toBeVisible();
    await expect(page.getByRole("link", { name: "Review code of tide_times" })).toBeVisible();

    // Editing one model slot says why the others wait.
    await page.goto("/app/system");
    await page.getByRole("button", { name: "Edit Drafting" }).click();
    await expect(page.getByText("Finish editing Drafting first.").first()).toBeVisible();
    await page.getByRole("button", { name: "Cancel" }).click();

    // The import prompt is one tap away, and "Other" covers any assistant.
    await page.goto("/app/memory");
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.getByRole("button", { name: "Import memories" }).click();
    await page.getByRole("button", { name: "Copy prompt" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Prompt copied." })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toContain("Export everything you remember about me.");
    await page.getByText("Show the prompt").click();
    await expect(page.getByText(/one fact per line/)).toBeVisible();
    await page.getByRole("combobox").click();
    await expect(page.getByRole("option", { name: "Other assistant" })).toBeVisible();
    await page.keyboard.press("Escape");
    expect(errors).toEqual([]);
    expect(problems).toEqual([]);
  });

  test("w8 phone: the menu navigates and closes, the tab pill keeps its place, the soul request opens", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    await expect(page.getByRole("navigation", { name: "Main" })).toBeHidden(); // no bottom bar, no rail
    const menu = page.getByRole("button", { name: /^Menu/ });
    await expect(menu).toHaveAccessibleName(/waiting for you/);
    await menu.click();
    const sheet = page.getByRole("dialog");
    await expect(sheet.getByRole("link", { name: /Waiting for you/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
    await expect(menu).toBeFocused();
    await menu.click();
    await sheet.getByRole("link", { name: "Briefs" }).click();
    await expect(sheet).toBeHidden();
    await expect(page).toHaveURL(/\/app\/work\/briefs$/);
    await expect(page.getByRole("heading", { level: 1, name: "Briefs" })).toBeVisible();

    // The pill shows the current tab, even when it sits past the pill's right edge.
    const pill = page.getByRole("navigation", { name: "Library pages" }).getByRole("list");
    const current = pill.getByRole("link", { name: "Briefs" });
    const [pillBox, tabBox] = [await pill.boundingBox(), await current.boundingBox()];
    expect(tabBox!.x + tabBox!.width).toBeLessThanOrEqual(pillBox!.x + pillBox!.width + 1);
    expect(await page.evaluate(() => window.scrollY)).toBe(0);

    // The soul request replaces the file list on a phone and takes focus.
    await page.goto("/app/memory");
    await page.getByRole("button", { name: "Talk to Dom about his soul" }).click();
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toBeFocused();
    await expect(page.getByRole("navigation", { name: "Memory files" })).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("phone: the search page has its own labelled form, prefilled and usable", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    await page.getByRole("button", { name: /^Menu/ }).click();
    await page.getByRole("dialog").getByRole("link", { name: "Search" }).click();
    await expect(page).toHaveURL(/\/app\/search$/);
    const field = page.getByRole("searchbox", { name: "Search Dom" });
    await expect(field).toBeVisible();
    await field.fill("plan");
    await field.press("Enter");
    await expect(page).toHaveURL(/\/app\/search\?q=plan$/);
    await expect(page.getByText("Results for “plan”.")).toBeVisible();
    await page.reload();
    await expect(field).toHaveValue("plan");
    expect(problems).toEqual([]);
  });

  test("deep links: each notice link opens or selects its item, and a gone one says so", async ({ page }) => {
    const problems = await watch(page);
    await page.clock.setFixedTime(PREVIEW_NOW);
    // A desktop task: its details open beside the list.
    await page.goto("/app/work?task=2");
    const task = page.getByRole("region", { name: "Look up opening hours for the library", exact: true });
    await expect(task).toBeVisible();
    // Closing it drops the link from the address, so a reload doesn't reopen it.
    await task.getByRole("button", { name: "Close details" }).click();
    await expect(page).toHaveURL(/\/app\/work$/);
    // One of Dom's own tasks, by its own link.
    await page.goto("/app/work?own=2");
    await expect(page.getByRole("region", { name: "Check the weather page for Saturday" })).toBeVisible();
    // Own work's address forwards a task link to the list; on its own it is the Own work page.
    await page.goto("/app/work/own-work?own=1");
    await expect(page).toHaveURL(/\/app\/work\?own=1$/);
    await expect(page.getByRole("region", { name: "Read about slow-travel itineraries" })).toBeVisible();
    await page.goto("/app/work/own-work");
    await expect(page.getByRole("heading", { level: 1, name: "Own work" })).toBeVisible();
    // Gone: a quiet note, dismissed with its glyph.
    await page.goto("/app/work?task=9999");
    await expect(page.getByRole("status").filter({ hasText: "That task is gone." })).toBeVisible();
    await page.getByRole("button", { name: "Dismiss" }).click();
    await expect(page.getByText("That task is gone.")).toBeHidden();

    // A proposal on Waiting: its card is selected in place.
    const waiting = await (await page.request.get("/api/waiting")).json();
    const card = waiting.cards.find((item: { type: string }) => item.type === "proposal");
    await page.goto(`/app/waiting?proposal=${card.id}`);
    await expect(page.locator(`#waiting-proposal-${card.id}`)).toBeFocused();
    await page.goto("/app/waiting?proposal=99999");
    await expect(page.getByRole("status").filter({ hasText: "That proposal is gone." })).toBeVisible();

    // A reminder, by its ID.
    await page.goto("/app/work/reminders?id=3"); // an old link names it by its number
    const charger = (await seeded(page)).charger;
    await expect(page.locator(`#reminder-row-${charger}`)).toBeFocused();
    await expect(page.locator(`#reminder-row-${charger}`)).toContainText("Pack a charger");
    await page.goto("/app/work/reminders?id=9999");
    await expect(page.getByRole("status").filter({ hasText: "That reminder is gone." })).toBeVisible();

    // Memory: the page itself.
    await page.goto("/app/memory");
    await expect(page.getByRole("heading", { level: 1, name: "Memory" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("deep links: a public id opens its item like the plain number of an old link", async ({ page }) => {
    const problems = await watch(page);
    await page.clock.setFixedTime(PREVIEW_NOW);
    const get = async (path: string) => (await page.request.get(path)).json();
    const desk = await get("/api/work/desk");
    const task = desk.history.find((row: { brief: string }) => row.brief.startsWith("Look up opening hours"));
    expect(task.id).toMatch(/^d[0-9a-f]{15}$/);
    await page.goto(`/app/work?task=${task.id}`);
    await expect(page.getByRole("region", { name: "Look up opening hours for the library", exact: true })).toBeVisible();
    const own = (await get("/api/work/own")).tasks.find((row: { goal: string }) => row.goal.startsWith("Check the weather page"));
    expect(own.id).toMatch(/^s[0-9a-f]{15}$/);
    await page.goto(`/app/work?own=${own.id}`);
    await expect(page.getByRole("region", { name: "Check the weather page for Saturday" })).toBeVisible();
    const reminder = (await get("/api/work/reminders")).reminders.find((row: { text: string }) => row.text.includes("Pack a charger"));
    expect(reminder.id).toMatch(/^r[0-9a-f]{15}$/);
    await page.goto(`/app/work/reminders?id=${reminder.id}`);
    await expect(page.locator(`#reminder-row-${reminder.id}`)).toBeFocused();
    const waiting = await get("/api/waiting");
    const card = waiting.cards.find((item: { type: string }) => item.type === "proposal");
    expect(card.id).toMatch(/^p[0-9a-f]{15}$/);
    await page.goto(`/app/waiting?proposal=${card.id}`);
    await expect(page.locator(`#waiting-proposal-${card.id}`)).toBeFocused();
    // An id of another kind names nothing.
    await page.goto(`/app/waiting?proposal=${reminder.id}`);
    await expect(page.getByRole("status").filter({ hasText: "That proposal is gone." })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("deep links: an ID no row can have says gone without asking the API, and the page still loads", async ({ page }) => {
    const problems = await watch(page);
    await page.clock.setFixedTime(PREVIEW_NOW);
    const charger = (await seeded(page)).charger;
    const asked: string[] = [];
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (url.pathname.startsWith("/api/")) asked.push(url.pathname + url.search);
    });
    for (const bad of ["0", "99999999999999999999", "12abc"]) {
      await page.goto(`/app/work?task=${bad}`);
      await expect(page.getByRole("status").filter({ hasText: "That task is gone." })).toBeVisible();
      await expect(page.getByText("Look up opening hours for the library").first()).toBeVisible();
      await page.goto(`/app/work?own=${bad}`);
      await expect(page.getByRole("status").filter({ hasText: "That task is gone." })).toBeVisible();
      await page.goto(`/app/work/own-work?own=${bad}`);
      await expect(page.getByRole("status").filter({ hasText: "That task is gone." })).toBeVisible();
      await page.goto(`/app/work/reminders?id=${bad}`);
      await expect(page.getByRole("status").filter({ hasText: "That reminder is gone." })).toBeVisible();
      await expect(page.locator(`#reminder-row-${charger}`)).toContainText("Pack a charger");
      await page.goto(`/app/waiting?proposal=${bad}`);
      await expect(page.getByRole("status").filter({ hasText: "That proposal is gone." })).toBeVisible();
      await expect(page.getByRole("heading", { name: "Memory", level: 2 })).toBeVisible();
    }
    expect(asked.filter((query) => /[?&](task|own|id)=/.test(query))).toEqual([]);
    expect(problems).toEqual([]);
  });

  test("deep links: Waiting asks for the linked proposal by ID, so a settled one older than the latest still comes", async ({ page }) => {
    const problems = await watch(page);
    const waiting = await (await page.request.get("/api/waiting")).json();
    const settled = waiting.settled[0];
    // The API answers without it unless the page names it: as if it were older than the latest 50.
    await page.route("**/api/waiting?*", async (route) => {
      const response = await route.fetch();
      const named = new URL(route.request().url()).searchParams.get("id");
      const json = await response.json();
      await route.fulfill({ response, json: named === String(settled.id) ? json : { ...json, settled: [] } });
    });
    await page.goto(`/app/waiting?proposal=${settled.id}`);
    await expect(page.locator(`#settled-${settled.id}`)).toBeFocused();
    await expect(page.getByText("That proposal is gone.")).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("work: the refresh brings Dom's own work up to date too, and says when it can't", async ({ page }) => {
    const problems = await watch(page);
    await page.clock.install({ time: PREVIEW_NOW });
    await page.goto("/app/work");
    await expect(page.getByText("Check the weather page for Saturday").first()).toBeVisible();
    let mode: "new" | "fail" = "new";
    await page.route("**/api/work/own*", async (route) => {
      if (mode === "fail") return route.fulfill({ status: 500, json: { detail: "Dom is busy" } });
      const response = await route.fetch();
      const json = await response.json();
      const planned = { ...json.tasks[0], id: 77, goal: "Find a quiet café near the station", status: "planned" };
      await route.fulfill({ response, json: { ...json, tasks: [planned, ...json.tasks] } });
    });
    await page.clock.runFor(4500);
    await expect(page.getByText("Find a quiet café near the station").first()).toBeVisible();
    mode = "fail";
    await page.clock.runFor(4500);
    await expect(page.getByRole("alert").filter({ hasText: "Couldn't refresh Dom's own work" })).toBeVisible();
    await expect(page.getByText("Find a quiet café near the station").first()).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("chats: a chat Dom can't reach is checked, hidden and shown again, and forgetting asks once more for its history", async ({ page }) => {
    const problems = await watch(page);
    const dialog = page.getByRole("alertdialog");
    await page.goto("/app/chats");
    const gone = page.getByRole("list", { name: "Chats Dom can't reach" });
    await expect(gone.getByText("Old book club")).toBeVisible();
    // Its history stays readable.
    await gone.getByRole("button", { name: "Messages in Old book club" }).click();
    await expect(gone.getByText("See you all at the next meeting.")).toBeVisible();

    await page.getByRole("button", { name: "Check now" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Checked \d+ chats?/ })).toBeVisible();

    // Hide moves it under Hidden; Show again brings it back.
    await gone.getByRole("button", { name: "Hide Old book club" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Hid chat." })).toBeVisible();
    await page.getByText("Hidden (2)").click();
    await page.getByRole("button", { name: "Show Old book club again" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Restored chat." })).toBeVisible();
    await expect(gone.getByText("Old book club")).toBeVisible();

    // Forget asks; Keep it changes nothing.
    await gone.getByRole("button", { name: "Forget Old book club" }).click();
    await expect(dialog.getByText("Forget Old book club?")).toBeVisible();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toBeHidden();
    // "Delete history too" is a second, explicit confirm; the request says both. (Answered here, so the preview keeps it.)
    let sent: unknown = null;
    await page.route("**/api/chats/forget", async (route) => {
      sent = route.request().postDataJSON();
      await route.fulfill({ json: { message: "Forgot chat and deleted its history.", ...(await (await page.request.get("/api/chats")).json()) } });
    });
    await gone.getByRole("button", { name: "Forget Old book club" }).click();
    await dialog.getByRole("checkbox", { name: "Delete history too" }).click();
    await dialog.getByRole("button", { name: "Forget chat" }).click();
    await expect(dialog.getByText("Delete every message from Old book club?")).toBeVisible();
    await dialog.getByRole("button", { name: "Keep the history" }).click();
    expect(sent).toBeNull();
    await gone.getByRole("button", { name: "Forget Old book club" }).click();
    await dialog.getByRole("checkbox", { name: "Delete history too" }).click();
    await dialog.getByRole("button", { name: "Forget chat" }).click();
    await dialog.getByRole("button", { name: "Delete history and forget" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Forgot chat and deleted its history." })).toBeVisible();
    expect(sent).toEqual({ chat_id: -4005, delete_history: true, confirm: true });
    expect(problems).toEqual([]);
  });

  test("chats: Fresh start asks first, then starts the chat fresh, and Undo puts the earlier messages back", async ({ page }) => {
    const problems = await watch(page);
    const dialog = page.getByRole("alertdialog");
    const chats = await (await page.request.get("/api/chats")).json();
    const chat = chats.chats[0];
    // Answered here, so the preview's chats keep their window for the other screens.
    const sent: unknown[] = [];
    await page.route("**/api/chats/fresh", async (route) => {
      const body = route.request().postDataJSON();
      sent.push(body);
      const message = body.undo ? `Put the earlier messages back in ${chat.title}.` : `Started ${chat.title} fresh. Nothing was deleted.`;
      await route.fulfill({ json: { message, ...chats } });
    });
    await page.goto("/app/chats");
    await expect(page.getByRole("button", { name: `Undo the fresh start in ${chat.title}` })).toHaveCount(0);
    // Not now changes nothing.
    await page.getByRole("button", { name: `Fresh start in ${chat.title}` }).click();
    await expect(dialog.getByText(`Start ${chat.title} fresh?`)).toBeVisible();
    await expect(dialog.getByText("Earlier messages leave Dom's prompt; nothing is deleted.")).toBeVisible();
    await dialog.getByRole("button", { name: "Not now" }).click();
    await expect(dialog).toBeHidden();
    expect(sent).toEqual([]);
    // Start fresh sends the chat; the toast says so, and Undo appears for that chat.
    await page.getByRole("button", { name: `Fresh start in ${chat.title}` }).click();
    await dialog.getByRole("button", { name: "Start fresh" }).click();
    await expect(page.getByRole("status").filter({ hasText: `Started ${chat.title} fresh.` })).toBeVisible();
    expect(sent).toEqual([{ chat_id: chat.id, undo: false }]);
    const undo = page.getByRole("button", { name: `Undo the fresh start in ${chat.title}` });
    await undo.click();
    await expect(page.getByRole("status").filter({ hasText: `Put the earlier messages back in ${chat.title}.` })).toBeVisible();
    expect(sent).toEqual([{ chat_id: chat.id, undo: false }, { chat_id: chat.id, undo: true }]);
    await expect(undo).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("memory: preview first, Edit on demand, tags as chips, core memories unpin through the save", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory?file=memory/people/4002.md");
    // Preview by default: rendered, no editor until Edit.
    await expect(page.getByRole("tab", { name: "Preview" })).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("textbox", { name: "Alex" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Save changes" })).toHaveCount(0);
    const preview = page.getByRole("tabpanel");
    await expect(preview.getByText("from: Weekend crew").first()).toBeVisible();
    await expect(preview.getByText("core, pinned by you")).toBeVisible();
    await expect(preview).not.toContainText("{chat");
    await page.getByRole("tab", { name: "Edit" }).click();
    await expect(page.getByRole("textbox", { name: "Alex" })).toHaveValue(/\{core owner 2026-11-21\}/);
    await expect(page.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await page.getByRole("tab", { name: "Preview" }).click();
    await expect(page.getByRole("textbox", { name: "Alex" })).toBeHidden();

    // The journal keeps its lines apart; the archive is read-only.
    await page.getByRole("button", { name: "Journal", exact: true }).click();
    await expect(page.getByRole("tabpanel").locator("br")).not.toHaveCount(0);
    await page.getByText("Archive").click();
    await page.getByRole("button", { name: "Journal, September 2026" }).click();
    await expect(page.getByText("Archive, read-only")).toBeVisible();
    await expect(page.getByRole("tab", { name: "Source" })).toBeVisible();
    await page.getByRole("button", { name: "Alex (former)" }).click();
    await expect(page.getByRole("tabpanel")).toContainText("Works at the bakery");

    // Core memories: who pinned each, and a delete that offers to unpin instead. The save is answered here.
    let saved: { file: string; content: string } | null = null;
    await page.route("**/api/memory/save", async (route) => {
      saved = route.request().postDataJSON();
      await route.fulfill({ json: { message: "Saved Alex.", content: saved!.content, version: "v" } });
    });
    await page.getByRole("button", { name: "Core memories" }).click();
    const core = page.getByRole("list", { name: "Core memories" });
    await expect(core.getByText("Pinned by Dom")).toBeVisible();
    await expect(core.getByText("Why: she talks about it all the time")).toBeVisible();
    await core.getByRole("button", { name: "Delete core memory: Allergic to peanuts" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Unpin, keep the line" }).click();
    await expect(page.getByRole("status").filter({ hasText: "Unpinned." })).toBeVisible();
    expect(saved!.file).toBe("memory/people/4002.md");
    expect(saved!.content).toContain("- Allergic to peanuts\n");
    expect(saved!.content).toContain("{core dom 2026-11-20: she talks about it all the time}");

    // Import sits beside Export, in a sheet.
    await page.getByRole("button", { name: "Import memories" }).click();
    await expect(page.getByRole("dialog", { name: "Import memories" })).toBeVisible();
    await page.getByRole("button", { name: "Close import" }).click();
    await expect(page.getByRole("dialog", { name: "Import memories" })).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("restart: the banner's button confirms, says why it was refused, then waits for a new Dom and reloads", async ({ page }) => {
    const problems = await watch(page);
    await page.route("**/api/models", async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), restart_required: true } });
    });
    let refuse = true;
    const restarts: unknown[] = [];
    await page.route("**/api/system/restart", async (route) => {
      restarts.push(route.request().postDataJSON());
      if (refuse) await route.fulfill({ status: 409, json: { detail: "A desktop task is running. Wait for it to finish or cancel it first." } });
      else await route.fulfill({ json: { ok: true, message: "Restarting…", boot: "old-boot" } });
    });
    let polls = 0;
    await page.route("**/api/health", async (route) => {
      polls += 1;
      // Down once, then the same process, then a new one: only the new one reloads the page.
      if (polls === 1) await route.abort();
      else await route.fulfill({ json: { ok: true, boot: polls < 3 ? "old-boot" : "new-boot", version: "v0.0.0" } });
    });
    await page.goto("/app/system");
    const banner = page.getByRole("region", { name: "Restart Dom to apply" });
    await expect(banner).toBeVisible();
    await expect(banner).toHaveScreenshot("restart-banner-desktop-dark.png");

    // Not now leaves Dom alone; the refusal shows its reason and keeps the button.
    await banner.getByRole("button", { name: "Restart Dom" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Not now" }).click();
    expect(restarts).toEqual([]);
    await banner.getByRole("button", { name: "Restart Dom" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Restart", exact: true }).click();
    await expect(banner.getByRole("alert")).toHaveText("Not restarted: A desktop task is running. Wait for it to finish or cancel it first.");
    await expect(banner.getByRole("button", { name: "Restart Dom" })).toBeEnabled();
    expect(polls).toBe(0);

    refuse = false;
    await page.evaluate(() => ((window as unknown as { marker: number }).marker = 1));
    await banner.getByRole("button", { name: "Restart Dom" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Restart", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: "Restarting…" })).toBeVisible();
    // The reload drops the marker the old page set.
    await expect.poll(() => page.evaluate(() => (window as unknown as { marker?: number }).marker), { timeout: 15_000 }).toBeUndefined();
    expect(polls).toBeGreaterThanOrEqual(3);
    expect(restarts).toEqual([{}, {}]);
    expect(problems).toEqual([]);
  });

  test("spend: the cap editor checks each amount, the monthly cap against the daily, and saves every cap", async ({ page }) => {
    const problems = await watch(page);
    const saved: Record<string, unknown>[] = [];
    await page.route("**/api/spend/caps", async (route) => {
      saved.push(route.request().postDataJSON());
      await route.fulfill({ json: await (await page.request.get("/api/spend")).json() });
    });
    await page.goto("/app/system/spend");
    const caps = page.getByRole("region", { name: "Caps" });
    const save = caps.getByRole("button", { name: "Save caps" });
    await expect(caps.getByRole("textbox", { name: "Daily cap", exact: true })).toHaveValue("1");
    await expect(caps.getByRole("textbox", { name: "Monthly cap", exact: true })).toHaveValue("30");
    await expect(save).toBeDisabled(); // nothing changed yet

    await caps.getByRole("textbox", { name: "Monthly cap", exact: true }).fill("0.5");
    await expect(caps.getByRole("alert")).toHaveText("The monthly cap must be at least the daily cap.");
    await expect(caps.getByRole("textbox", { name: "Monthly cap", exact: true })).toHaveAttribute("aria-invalid", "true");
    await expect(save).toBeDisabled();
    await caps.getByRole("textbox", { name: "Daily cap", exact: true }).fill("two dollars");
    await expect(caps.getByRole("alert").first()).toHaveText("Enter an amount from 0 to 100,000, or leave it empty.");
    await caps.getByRole("textbox", { name: "Web search", exact: true }).fill("-1");
    await expect(caps.getByRole("alert")).toHaveCount(2);

    await caps.getByRole("textbox", { name: "Daily cap", exact: true }).fill("2");
    await caps.getByRole("textbox", { name: "Monthly cap", exact: true }).fill(""); // empty: no monthly cap
    await caps.getByRole("textbox", { name: "Web search", exact: true }).fill("1.5");
    await caps.getByRole("switch", { name: "Caps apply to your DM too" }).click();
    await expect(caps.getByRole("alert")).toHaveCount(0);
    await save.click();
    await expect.poll(() => saved.length).toBe(1);
    expect(saved[0]).toEqual({
      revision: expect.any(String), daily_spend_cap_usd: 2, monthly_spend_cap_usd: 0, cap_owner_dm: true,
      area_caps: { chat: null, media: 5, search: 1.5, desktop: null, memory: null },
    });
    // The table carries every figure the chart shows.
    await page.getByText("Show as a table").click();
    await expect(page.getByRole("table", { name: "Daily spend by area, last 30 days" }).getByRole("row")).toHaveCount(31);
    expect(problems).toEqual([]);
  });

  test("services: a secret is never shown or echoed, only set or not set, and the box empties after a save", async ({ page }) => {
    const problems = await watch(page);
    const view = await (await page.request.get("/api/services")).json();
    const klipy = view.services.find((service: { id: string }) => service.id === "klipy");
    // The API itself never carries a secret's value.
    for (const field of klipy.fields) if (field.kind === "secret") expect(field.value).toBeNull();
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/api/services/save", async (route) => {
      bodies.push(route.request().postDataJSON());
      const after = structuredClone(view);
      after.services.find((service: { id: string }) => service.id === "klipy").fields[0].is_set = true;
      await route.fulfill({ json: after });
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const card = page.getByRole("region", { name: "GIFs (KLIPY)" });
    await expect(card.getByText("Not set", { exact: true })).toBeVisible();
    const box = card.getByRole("textbox", { name: "KLIPY API key", exact: true });
    await expect(box).toHaveAttribute("type", "password");
    await expect(box).toHaveValue("");
    await box.fill("example-made-up-key");
    await card.getByRole("button", { name: "Save GIFs (KLIPY)" }).click();
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]).toEqual({ revision: view.revision, id: "klipy", fields: { [klipy.fields[0].name]: "example-made-up-key" } });
    await expect(card.getByText("Set", { exact: true })).toBeVisible();
    await expect(box).toHaveValue("");
    expect(await page.content()).not.toContain("example-made-up-key");
    expect(problems).toEqual([]);
  });

  test("services: a card's test result region is in the accessibility tree before Testing… arrives", async ({ page }) => {
    const problems = await watch(page);
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/services/test", async (route) => {
      await held;
      await route.fulfill({ json: { ok: true, latency_ms: 120, detail: "Answered." } });
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const card = page.getByRole("region", { name: "GIFs (KLIPY)" });
    const live = card.locator('[aria-live="polite"]');
    // Empty but rendered: a live region that only appears with its text is one a screen reader may never announce.
    await expect(live).toHaveText("");
    expect(await live.evaluate((node) => getComputedStyle(node).display)).not.toBe("none");
    await card.getByRole("button", { name: "Test GIFs (KLIPY)" }).click();
    await expect(live).toHaveText("Testing…");
    release();
    await expect(live).toContainText("Answered.");
    expect(problems).toEqual([]);
  });

  test("google: the card shows credentials only as set or not set, and each switch is its own request", async ({ page }) => {
    const problems = await watch(page);
    const start = await (await page.request.get("/api/integrations/google")).json();
    // Fresh preview: nothing configured and nothing connected, and the API never carries a credential value.
    expect(start).toMatchObject({ client_id_set: false, client_secret_set: false, status: "disconnected" });
    expect(JSON.stringify(start)).not.toMatch(/GOCSPX|ya29|1\/\//);
    const connected = {
      ...start, client_id_set: true, client_secret_set: true, redirect_uri: "https://dom.example.org/api/integrations/google/callback",
      status: "connected", connected_at: "2026-11-27T10:00:00+00:00",
      own_calendars_granted: false, calendars: [],
      switches: [
        { id: "calendar_read", label: "Calendar: read events", on: false, granted: true },
        { id: "calendar_write", label: "Dom's own calendars: create them, add, move and delete events there (each needs your approval)", on: false, granted: false },
        { id: "gmail_read", label: "Gmail: search and read mail", on: false, granted: false },
        { id: "gmail_drafts", label: "Gmail: save drafts (each needs your approval; Dom never sends)", on: false, granted: true },
        { id: "drive_files", label: "Files in Google Drive: read the files he made and the ones you hand him", on: false, granted: false, extra: true },
        { id: "contacts_read", label: "Contacts: look up a name for an email address or phone number", on: false, granted: true, extra: true },
      ],
    };
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/api/integrations/google", (route) => route.fulfill({ json: connected }));
    await page.route("**/api/integrations/google/switch", async (route) => {
      const body = route.request().postDataJSON();
      bodies.push(body);
      connected.switches = connected.switches.map((item) => (item.id === body.id ? { ...item, on: body.on } : item));
      await route.fulfill({ json: connected });
    });
    await page.goto("/app/system?google=connected");
    // Google's redirect opens Services, says it worked and leaves the address clean.
    await expect(page.getByRole("tab", { name: "Services", selected: true })).toBeVisible();
    await expect(page.getByText("Google connected. Turn on what Dom may use.")).toBeVisible();
    await expect.poll(() => page.url()).not.toContain("google=");
    const card = page.getByRole("region", { name: "Google Calendar, Gmail, Drive and Contacts" });
    await expect(card.getByText("Client ID: set")).toBeVisible();
    await expect(card.getByText("Client secret: set")).toBeVisible();
    await expect(card.getByText("https://dom.example.org/api/integrations/google/callback")).toBeVisible();
    // A permission Google did not grant is locked.
    await expect(card.getByRole("switch", { name: "Gmail: search and read mail" })).toBeDisabled();
    // A connection from before Dom kept his own calendars says what to do, and locks that switch.
    await expect(card.getByText("Reconnect to let Dom keep his own calendars.")).toBeVisible();
    await expect(card.getByRole("switch", { name: /^Dom's own calendars/ })).toBeDisabled();
    await card.getByRole("switch", { name: "Calendar: read events" }).click();
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]).toEqual({ id: "calendar_read", on: true });
    await expect(card.getByRole("switch", { name: "Calendar: read events" })).toBeChecked();
    await expect(card.getByRole("button", { name: "Disconnect Google" })).toBeVisible();
    // A newer permission is asked for only when wanted: its switch is locked and Reconnect asks for just that one.
    await expect(card.getByRole("switch", { name: /^Files in Google Drive/ })).toBeDisabled();
    await expect(card.getByRole("switch", { name: /^Contacts/ })).toBeEnabled();
    const asked: unknown[] = [];
    await page.route("**/api/integrations/google/connect", async (route) => {
      asked.push(route.request().postDataJSON());
      await route.fulfill({ json: { url: "/app/system?asked=1" } });
    });
    await card.getByRole("button", { name: "Reconnect to allow" }).click();
    await expect.poll(() => asked.length).toBe(1);
    expect(asked[0]).toEqual({ also: ["drive_files"] });
    expect(problems).toEqual([]);
  });

  test("google: Dom's files are listed by name with a link to his folder and the file picker", async ({ page }) => {
    const problems = await watch(page);
    const start = await (await page.request.get("/api/integrations/google")).json();
    const connected = {
      ...start, client_id_set: true, client_secret_set: true, redirect_uri: "https://dom.example.org/api/integrations/google/callback",
      status: "connected", connected_at: "2026-11-27T10:00:00+00:00", own_calendars_granted: false, calendars: [],
      picker_ready: true, picker_path: "/google/picker",
      switches: [{ id: "drive_files", label: "Files in Google Drive: read the files he made and the ones you hand him", on: true, granted: true, extra: true }],
    };
    await page.route("**/api/integrations/google", (route) => route.fulfill({ json: connected }));
    await page.route("**/api/integrations/google/files", (route) =>
      route.fulfill({
        json: {
          folder: { name: "Dom", url: "https://drive.google.com/drive/folders/example" },
          files: [{ name: "Trip plan", kind: "Google Doc" }, { name: "Gym log", kind: "Google Sheet" }],
          more: false,
        },
      }),
    );
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const card = page.getByRole("region", { name: "Google Calendar, Gmail, Drive and Contacts" });
    await expect(card.getByText("Trip plan")).toBeVisible();
    await expect(card.getByText("Google Sheet")).toBeVisible();
    await expect(card.getByRole("link", { name: "Open Dom's folder" })).toHaveAttribute("href", "https://drive.google.com/drive/folders/example");
    await expect(card.getByRole("link", { name: "Hand Dom a file" })).toHaveAttribute("href", "/google/picker");
    expect(problems).toEqual([]);
  });

  test("google: Dom's calendars are listed with their colour and count, and one is removed only after a confirm", async ({ page }) => {
    const problems = await watch(page);
    const start = await (await page.request.get("/api/integrations/google")).json();
    const calendars = [
      { id: "plan@group.calendar.example.org", name: "Dom - Planning", color: "#16a765", upcoming: 3, more: false },
      { id: "louis@group.calendar.example.org", name: "Dom - Louis", color: "", upcoming: null, more: false },
    ];
    const connected = {
      ...start, client_id_set: true, client_secret_set: true, redirect_uri: "https://dom.example.org/api/integrations/google/callback",
      status: "connected", connected_at: "2026-11-27T10:00:00+00:00", own_calendars_granted: true,
      calendars: calendars.map(({ id, name }) => ({ id, name })),
      switches: [{ id: "calendar_write", label: "Dom's own calendars: create them, add, move and delete events there (each needs your approval)", on: true, granted: true }],
    };
    const removed: unknown[] = [];
    await page.route("**/api/integrations/google", (route) => route.fulfill({ json: connected }));
    await page.route("**/api/integrations/google/calendars", (route) => route.fulfill({ json: { calendars } }));
    await page.route("**/api/integrations/google/calendars/remove", async (route) => {
      const body = route.request().postDataJSON();
      removed.push(body);
      calendars.splice(calendars.findIndex((item) => item.id === body.id), 1);
      connected.calendars = calendars.map(({ id, name }) => ({ id, name }));
      await route.fulfill({ json: connected });
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const card = page.getByRole("region", { name: "Google Calendar, Gmail, Drive and Contacts" });
    await expect(card.getByText("Reconnect to let Dom keep his own calendars.")).toHaveCount(0);
    await expect(card.getByText("Dom - Planning")).toBeVisible();
    await expect(card.getByText("3 upcoming")).toBeVisible();
    await expect(card.getByText("events unknown")).toBeVisible();
    // Every icon button has a name and a tooltip; removing asks first and Keep it changes nothing.
    const trash = card.getByRole("button", { name: "Remove Dom - Planning" });
    await trash.hover();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Remove Dom - Planning" })).toBeVisible();
    await trash.click();
    await expect(page.getByRole("alertdialog")).toContainText("Remove Dom - Planning?");
    await page.getByRole("button", { name: "Keep it" }).click();
    expect(removed).toEqual([]);
    await trash.click();
    await page.getByRole("button", { name: "Remove", exact: true }).click();
    await expect.poll(() => removed.length).toBe(1);
    expect(removed[0]).toEqual({ id: "plan@group.calendar.example.org" });
    await expect(card.getByText("Dom - Planning")).toHaveCount(0);
    await expect(card.getByText("Dom - Louis")).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("google: meeting windows are edited as days and times and saved as one request", async ({ page }) => {
    const problems = await watch(page);
    const start = await (await page.request.get("/api/integrations/google")).json();
    const connected = {
      ...start, client_id_set: true, client_secret_set: true, redirect_uri: "https://dom.example.org/api/integrations/google/callback",
      status: "connected", connected_at: "2026-11-27T10:00:00+00:00", own_calendars_granted: true, calendars: [],
      switches: [{ id: "calendar_read", label: "Calendar: read events", on: true, granted: true }],
    };
    let booking = {
      windows: [{ days: ["mon", "tue"], start: "19:00", end: "22:00" }], notice_hours: 12, ahead_days: 14, invite_friends: false,
      zone: "UTC", calendar: "Dom - Bookings", calendar_made: false, ready: true,
    };
    const saved: Record<string, unknown>[] = [];
    await page.route("**/api/integrations/google", (route) => route.fulfill({ json: connected }));
    await page.route("**/api/integrations/google/calendars", (route) => route.fulfill({ json: { calendars: [] } }));
    await page.route("**/api/integrations/google/booking", async (route) => {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON();
        saved.push(body);
        booking = { ...booking, ...body };
        await route.fulfill({ json: { ...booking, note: "Dom asked you to approve making the calendar 'Dom - Bookings'." } });
      } else {
        await route.fulfill({ json: booking });
      }
    });
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const section = page.getByRole("region", { name: "Google Calendar, Gmail, Drive and Contacts" }).getByRole("region", { name: "Meeting windows" });
    await expect(section.getByText("Dom will ask before he makes the calendar")).toBeVisible();
    const days = section.getByRole("group", { name: "Days for window 1" });
    await expect(days.getByRole("button", { name: "Mon" })).toHaveAttribute("aria-pressed", "true");
    await expect(days.getByRole("button", { name: "Wed" })).toHaveAttribute("aria-pressed", "false");
    await days.getByRole("button", { name: "Wed" }).click();
    await expect(days.getByRole("button", { name: "Wed" })).toHaveAttribute("aria-pressed", "true");
    // A second window, Saturday afternoon; a window with no day or an end before its start cannot be saved.
    await section.getByRole("button", { name: "Add a window" }).click();
    const second = section.getByRole("group", { name: "Days for window 2" });
    for (const day of ["Mon", "Tue", "Wed", "Thu", "Fri"]) await second.getByRole("button", { name: day }).click();
    await expect(section.getByRole("button", { name: "Save meeting windows" })).toBeDisabled();
    await second.getByRole("button", { name: "Sat" }).click();
    await section.getByLabel("Window 2 start").fill("13:00");
    await section.getByLabel("Window 2 end").fill("18:00");
    await section.getByLabel("Least notice, in hours").fill("6");
    await section.getByRole("switch", { name: /Invite the friend/ }).click();
    // Every icon button has a name and a tooltip.
    const trash = section.getByRole("button", { name: "Remove window 1" });
    await trash.hover();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Remove window 1" })).toBeVisible();
    await section.getByRole("button", { name: "Save meeting windows" }).click();
    await expect.poll(() => saved.length).toBe(1);
    expect(saved[0]).toEqual({
      windows: [
        { days: ["mon", "tue", "wed"], start: "19:00", end: "22:00" },
        { days: ["sat"], start: "13:00", end: "18:00" },
      ],
      notice_hours: 6, ahead_days: 14, invite_friends: true,
    });
    await expect(page.getByText("Dom asked you to approve making the calendar")).toBeVisible();
    // Removing every window and saving means no booking at all.
    await section.getByRole("button", { name: "Remove window 2" }).click();
    await section.getByRole("button", { name: "Remove window 1" }).click();
    await expect(section.getByText("No windows yet, so Dom books nothing.")).toBeVisible();
    await section.getByRole("button", { name: "Save meeting windows" }).click();
    await expect.poll(() => saved.length).toBe(2);
    expect((saved[1] as { windows: unknown[] }).windows).toEqual([]);
    expect(problems).toEqual([]);
  });

  test("home: For you's buttons hand a noticing to Dom or let it go, and it leaves the list", async ({ page }) => {
    const problems = await watch(page);
    const decided: unknown[] = [];
    await page.route("**/api/noticings/decide", async (route) => {
      const body = route.request().postDataJSON();
      decided.push(body);
      await route.fulfill({ json: { ok: true, message: body.decision === "accept" ? "Dom's on it." : "Let go.", noticing: null, noticings: [], pending_count: 0, kinds: [], statuses: [] } });
    });
    await page.goto("/app/today");
    const forYou = page.getByRole("region", { name: "For you" }).or(page.locator('[aria-labelledby="for-you-title"]'));
    const ids = (await (await page.request.get("/api/noticings")).json()).noticings.map((item: { id: number; title: string }) => item);
    const train = ids.find((item: { title: string }) => item.title.startsWith("Saturday"));
    const alex = ids.find((item: { title: string }) => item.title.startsWith("Ask Alex"));
    await forYou.getByRole("button", { name: /^Let's do it\s*: Saturday's train/ }).click();
    await expect(forYou.getByText("Saturday's train needs booking")).toHaveCount(0);
    await expect(page.getByText("Dom's on it.")).toBeVisible();
    await forYou.getByRole("button", { name: /^Not now\s*: Ask Alex/ }).click();
    await expect(forYou.getByText("Ask Alex how the night shift went")).toHaveCount(0);
    expect(decided).toEqual([{ id: train.id, decision: "accept" }, { id: alex.id, decision: "dismiss" }]);
    await expect(forYou.getByText("Nothing new.", { exact: false })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("home: goals are added, edited and paused, and Done asks first", async ({ page }) => {
    const problems = await watch(page);
    const writes: [string, unknown][] = [];
    const listing = await (await page.request.get("/api/goals")).json();
    await page.route("**/api/goals/*", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      writes.push([new URL(route.request().url()).pathname, route.request().postDataJSON()]);
      await route.fulfill({ json: { ok: true, message: "Saved.", ...listing } });
    });
    await page.goto("/app/today");
    const goals = page.locator('[aria-labelledby="goals-title"]');
    const walk = listing.goals.find((goal: { text: string }) => goal.text.startsWith("Walk"));

    await goals.getByRole("button", { name: "Add a goal" }).click();
    await goals.getByRole("textbox", { name: "Goal", exact: true }).fill("Read one book a month");
    await goals.getByRole("button", { name: "Add goal" }).click();
    await expect.poll(() => writes.length).toBe(1);

    await goals.getByRole("button", { name: `Edit goal: ${walk.text}` }).click();
    await expect(goals.getByRole("textbox", { name: "Goal", exact: true })).toHaveValue(walk.text);
    await goals.getByRole("textbox", { name: "Goal", exact: true }).fill("Walk 9,000 steps most days");
    await goals.getByRole("button", { name: "Save goal" }).click();
    await expect.poll(() => writes.length).toBe(2);

    await goals.getByRole("button", { name: `Pause goal: ${walk.text}` }).click();
    await expect.poll(() => writes.length).toBe(3);
    await goals.getByRole("button", { name: `Mark done: ${walk.text}` }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog.getByText("Mark this goal done?")).toBeVisible();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    expect(writes).toHaveLength(3);
    await goals.getByRole("button", { name: `Mark done: ${walk.text}` }).click();
    await dialog.getByRole("button", { name: "Mark done" }).click();
    await expect.poll(() => writes.length).toBe(4);
    expect(writes).toEqual([
      ["/api/goals/create", { text: "Read one book a month", category: "", target_date: null, check_in_rhythm: "" }],
      ["/api/goals/update", { id: walk.id, text: "Walk 9,000 steps most days", category: "health", check_in_rhythm: "every_few_days", clear_target_date: true }],
      ["/api/goals/status", { id: walk.id, status: "paused" }],
      ["/api/goals/status", { id: walk.id, status: "done" }],
    ]);
    expect(problems).toEqual([]);
  });

  test("search: the mode sits in the field, words stay the default, a new mode searches again and is remembered", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/search?q=train");
    const modes = page.getByRole("main").getByRole("group", { name: "Search mode" });
    const words = modes.getByRole("button", { name: "Search by words" });
    const meaning = modes.getByRole("button", { name: "Search by meaning" });
    await expect(words).toHaveAttribute("aria-pressed", "true");
    await expect(meaning).toHaveAttribute("aria-pressed", "false");
    const asked = page.waitForRequest((request) => request.url().includes("/api/search?") && request.url().includes("mode=meaning"));
    await meaning.click();
    await asked;
    await expect(page).toHaveURL(/\/app\/search\?q=train&mode=meaning$/);
    await expect(meaning).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("banner").getByRole("button", { name: "Search by meaning" })).toHaveAttribute("aria-pressed", "true");
    // The choice is remembered: the top box starts in meaning on another page, until words is picked again.
    await page.goto("/app/work/reminders");
    await expect(page.getByRole("banner").getByRole("button", { name: "Search by meaning" })).toHaveAttribute("aria-pressed", "true");
    await page.goto("/app/search?q=train&mode=meaning");
    const keyword = page.waitForRequest((request) => /\/api\/search\?q=train$/.test(request.url()));
    await page.getByRole("main").getByRole("button", { name: "Search by words" }).click();
    await keyword;
    await expect(page).toHaveURL(/\/app\/search\?q=train$/);
    expect(problems).toEqual([]);
  });

  test("search: hits sort by score, show their strength quietly, and work without scores", async ({ page }) => {
    const problems = await watch(page);
    const hit = (title: string, extra: Record<string, unknown> = {}) => ({ title, text: `${title} text`, href: "/app/memory", at: "", full: true, ...extra });
    await page.route("**/api/search?*", (route) =>
      route.fulfill({
        json: {
          query: "train",
          mode: "meaning",
          groups: [
            { kind: "memory", label: "Memory", hits: [hit("Weak one", { score: 0.38, match: "weak" }), hit("Strong one", { score: 0.81, match: "strong" })] },
            { kind: "messages", label: "Messages", hits: [hit("Best overall", { score: 0.9, match: "strong" }), hit("No score")] },
          ],
        },
      }));
    await page.goto("/app/search?q=train&mode=meaning");
    await expect(page.locator("section[aria-labelledby^='search-'] [data-slot='card-title']")).toHaveText(["Messages", "Memory"]);
    const memory = page.getByRole("region", { name: "Memory" }).getByRole("link");
    await expect(memory.first()).toContainText("Strong one");
    await expect(memory.first()).toContainText("strong match");
    await expect(memory.nth(1)).toContainText("weak match");
    await expect(page.getByRole("region", { name: "Messages" }).getByRole("link").nth(1)).not.toContainText("match");
    expect(problems).toEqual([]);
  });

  test("settings: a staged embedding model reindexes only on Confirm, shows progress, and Cancel stops it", async ({ page }) => {
    const problems = await watch(page);
    let state: "idle" | "running" = "idle";
    const actions: string[] = [];
    await page.route("**/api/memory/index/estimate", (route) =>
      route.fulfill({ json: { items: 240, rough_seconds: 132, model: "example/embed-small", staged: state === "idle", rebuild: false } }));
    await page.route("**/api/memory/index/progress", (route) =>
      route.fulfill({ json: { done: state === "running" ? 60 : 0, left: state === "running" ? 180 : 240, model: state === "running" ? "example/embed-small" : "", state, last_error: "", stale: false } }));
    await page.route(/\/api\/memory\/index\/(confirm|cancel)$/, async (route) => {
      const action = new URL(route.request().url()).pathname.split("/").pop()!;
      actions.push(action);
      state = action === "confirm" ? "running" : "idle";
      await route.fulfill({ json: { ok: true } });
    });
    await page.goto("/app/system");
    const index = page.getByRole("region", { name: "Meaning index" });
    await expect(index.getByText("example/embed-small")).toBeVisible();
    await expect(index.getByText("240 items, about 2 minutes.", { exact: false })).toBeVisible();
    expect(actions).toEqual([]); // nothing starts until Confirm
    await index.getByRole("button", { name: "Confirm reindex" }).click();
    await expect(index.getByText("Running")).toBeVisible();
    await expect(index.getByRole("progressbar", { name: "Items indexed" })).toBeVisible();
    await index.getByRole("button", { name: "Cancel reindex" }).click();
    await expect(index.getByText("Idle")).toBeVisible();
    expect(actions).toEqual(["confirm", "cancel"]);
    expect(problems).toEqual([]);
  });

  test("settings: assistant mode switches on, saves its schedule and shows why a message waited", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    const mode = page.getByRole("switch", { name: "Assistant mode" });
    await expect(mode).toHaveAttribute("aria-checked", "false");
    const card = page.getByRole("region", { name: "Assistant schedule" });
    await expect(card).toContainText("Assistant mode is off.");
    await mode.click();
    await expect(page.getByRole("status").filter({ hasText: "Assistant mode: on." })).toBeVisible();
    await expect(card).toContainText("Last, 2026-11-21: sent");
    await expect(card).toContainText("waiting: Dom is asleep");
    const save = card.getByRole("button", { name: "Save schedule" });
    await expect(save).toBeDisabled();
    await card.getByLabel("Morning plan").fill("07:15");
    await card.getByLabel("Evening wrap-up").fill("");
    await save.click();
    await expect(page.getByRole("status").filter({ hasText: "Assistant schedule saved." })).toBeVisible();
    await page.reload();
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    await expect(page.getByRole("region", { name: "Assistant schedule" }).getByLabel("Morning plan")).toHaveValue("07:15");
    await expect(page.getByRole("region", { name: "Assistant schedule" }).getByLabel("Evening wrap-up")).toHaveValue("");
    await expect(page.getByRole("switch", { name: "Assistant mode" })).toHaveAttribute("aria-checked", "true");
    expect(problems).toEqual([]);
  });

  test("settings: What Dom may do narrows by search and keeps its sections", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "What Dom may do" }).click();
    for (const name of ["Messaging", "Assistant", "Media", "Desktop", "Memory", "Safety"]) {
      await expect(page.getByRole("heading", { level: 2, name, exact: true })).toBeVisible();
    }
    // "scan level" names only the leak scan's level in Safety ("leak" alone also finds /relay's leak check in Messaging).
    await page.getByLabel("Find a setting").fill("scan level");
    await expect(page.getByRole("heading", { level: 2, name: "Safety" })).toBeVisible();
    await expect(page.getByRole("heading", { level: 2, name: "Messaging" })).toHaveCount(0);
    await expect(page.getByRole("radio", { name: "Standard" })).toBeAttached();
    await page.getByLabel("Find a setting").fill("nothing like this");
    await expect(page.getByText("No setting matches")).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("keyboard focus is visible and the skip link leads to the page", async ({ page }) => {
    await page.goto("/app");
    await page.keyboard.press("Tab");
    const skip = page.getByRole("link", { name: "Skip to content" });
    await expect(skip).toBeFocused();
    await expect(skip).toBeVisible();
    await page.keyboard.press("Tab");
    const outline = await page.evaluate(() => getComputedStyle(document.activeElement!).outlineStyle);
    expect(outline).toBe("solid");
  });

  test("links inside /app change the page without a reload, and the theme switch persists", async ({ page }) => {
    await page.goto("/app");
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Settings" }).click();
    await expect(page).toHaveURL(/\/app\/system$/);
    await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
    await page.getByRole("navigation", { name: "Settings pages" }).getByRole("link", { name: "Usage" }).click();
    await expect(page).toHaveURL(/\/app\/system\/usage$/);
    await expect(page.getByRole("heading", { level: 1, name: "Usage" })).toBeVisible();
    await page.getByRole("button", { name: "Switch to the light theme" }).click();
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  });

  test("tooltips don't animate under reduced motion", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/app/gallery");
    await page.getByRole("button", { name: "Edit reminder" }).focus();
    const tip = page.locator("[data-slot=tooltip-content]").filter({ hasText: "Edit reminder" });
    await expect(tip).toBeVisible();
    expect(await tip.evaluate((node) => getComputedStyle(node).animationName)).toBe("none");
  });

  test("turns: the owner DM's traced turn links to the standalone trace page", async ({ page }) => {
    const problems = await watch(page);
    await page.route("**/api/system/turns", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.turns = data.turns.map((turn: object) => ({ ...turn, has_trace: true }));
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/system/turns");
    await page.getByRole("button", { name: /^Replied in 1 bubble.*Your DM/ }).first().click();
    // Talk's window holds only the newest messages, so every turn, the owner's included, opens its own trace page.
    await expect(page.getByRole("link", { name: "Open the full trace" })).toHaveAttribute("href", /^\/app\/system\/turns\/\d+$/);
    expect(problems).toEqual([]);
  });

  test("waiting: a Google approval card is not labelled as a desktop permission", async ({ page }) => {
    const problems = await watch(page);
    await page.route("**/api/waiting", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const card = { site: "", created_at: "2026-11-22T20:00:00+00:00", can_allow_always: true, dashboard_only: false };
      data.desktop_permissions = [
        { ...card, id: 7001, action: "calendar_add", action_label: "Add a calendar event", google: true, detail: "Add: Dentist" },
        { ...card, id: 7002, action: "visit_site", action_label: "Visit unfamiliar sites", google: false, site: "example.org", detail: "" },
      ];
      data.count += 2;
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/waiting");
    const google = page.getByRole("group", { name: "Add a calendar event" });
    await expect(google).toContainText("Google approval");
    await expect(google).not.toContainText("Desktop permission");
    await expect(google.getByText("Google Calendar", { exact: true })).toBeVisible();
    await expect(page.getByRole("group", { name: "Visit unfamiliar sites" })).toContainText("Desktop permission");
    // Both hold up a task, so they come first, under their own heading.
    await expect(page.getByRole("heading", { name: "Holding up a task" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("waiting and access: an owner-started guest run offers no session, a guest's own request does", async ({ page }) => {
    const problems = await watch(page);
    const card = { site: "", google: false, created_at: "2026-11-22T20:00:00+00:00", can_allow_always: false, dashboard_only: false, action: "guest_desktop" };
    const perms = [
      { ...card, id: 7101, action_label: "Guest asked for the desktop", detail: "Book club: compare two library apps", can_allow_session: true, session_hours: 5 },
      { ...card, id: 7102, action_label: "Owner-started guest run", detail: "Book club: find the venue's hours", can_allow_session: false },
    ];
    await page.route("**/api/waiting", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.desktop_permissions = perms;
      data.count += 2;
      await route.fulfill({ response, json: data });
    });
    await page.route("**/api/access", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.pending_permissions = perms;
      await route.fulfill({ response, json: data });
    });
    await page.goto("/app/waiting");
    const guest = page.getByRole("group", { name: "Guest asked for the desktop" });
    const owner = page.getByRole("group", { name: "Owner-started guest run" });
    // A guest's own request gives a day pass, and the screenshot window is the configured one.
    await expect(guest.getByRole("button", { name: "Allow for today" })).toBeVisible();
    await expect(guest.getByRole("button", { name: "Today + 5h screenshots" })).toBeVisible();
    await expect(owner.getByRole("button", { name: "Allow once" })).toBeVisible();
    await expect(owner.getByRole("button", { name: /screenshots$/ })).toHaveCount(0);
    await expect(owner.getByRole("button", { name: "Allow always" })).toHaveCount(0);

    await page.goto("/app/system/access");
    const pending = page.getByText("Pending approvals (2)").locator("xpath=ancestor::*[@data-slot='card'][1]");
    await expect(pending.getByRole("button", { name: "Today + 5h screenshots" })).toHaveCount(1);
    await expect(pending.getByRole("button", { name: "Allow for today" })).toHaveCount(1);
    await expect(pending.getByRole("button", { name: "Allow once" })).toHaveCount(1);
    await expect(pending.getByRole("button", { name: "Allow always" })).toHaveCount(0);
    expect(problems).toEqual([]);
  });

  test("waiting: edits to one note are one group, and Approve all says what became of each, in place too", async ({ page }) => {
    const problems = await watch(page);
    const before = await (await page.request.get("/api/waiting")).json();
    // The preview starts with three edits to MEMORY.md; an earlier test may have rejected one.
    const ids: number[] = before.cards
      .filter((card: { kind?: string; file?: string }) => card.kind === "memory_edit" && card.file === "memory/MEMORY.md")
      .map((card: { id: number }) => card.id);
    expect(ids.length).toBeGreaterThanOrEqual(2);
    const [first, second] = ids;
    const third = ids.length > 2 ? ids[2] : 999999; // a proposal no longer pending is skipped as already handled
    const all = before.cards.filter((card: { kind?: string }) => card.kind === "memory_edit" || card.kind === "memory_fact").length;
    // The answer is mocked, so the shared preview keeps its proposals: one approved, one refused, one skipped.
    let sent: unknown = null;
    await page.route("**/api/waiting/approve-all", async (route) => {
      sent = route.request().postDataJSON();
      const refused = "memory/MEMORY.md changed since this proposal was created.";
      await route.fulfill({
        json: {
          ...before,
          cards: before.cards.filter((card: { id: number }) => card.id !== first && card.id !== third),
          ok: false,
          message: `Approved 1. 1 skipped. 1 still pending: ${refused}`,
          approved: [first],
          failed: [{ id: second, message: refused }],
          skipped: [{ id: third, reason: "already handled" }],
        },
      });
    });
    await page.goto("/app/waiting");
    const group = page.getByRole("group", { name: "memory/MEMORY.md" });
    await expect(group).toContainText(`${ids.length} changes to one note`);
    await expect(group.getByRole("list", { name: "Changes to memory/MEMORY.md, oldest first" }).getByRole("listitem")).toHaveCount(ids.length);

    // Every memory edit is in this one note, so the group's Approve all is the only one on the page.
    expect(all).toBe(ids.length);
    await expect(page.getByRole("button", { name: /^Approve all/ })).toHaveCount(1);
    // Its Reject is the destructive one, like every other Reject.
    await expect(group.getByRole("button", { name: `Reject #${first}` })).toHaveClass(/\bbg-coral-tint\b/);
    // It asks first, as the page-wide one does; Not yet leaves everything as it was.
    const approveNote = group.getByRole("button", { name: `Approve all ${ids.length} in this note (memory/MEMORY.md)` });
    await approveNote.click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toContainText(`Approve ${ids.length} changes to memory/MEMORY.md?`);
    await dialog.getByRole("button", { name: "Not yet" }).click();
    expect(sent).toBeNull();

    await approveNote.click();
    await dialog.getByRole("button", { name: `Approve ${ids.length}` }).click();
    await expect.poll(() => sent).toMatchObject({ ids });
    const results = page.getByRole("region", { name: "Approve all" });
    await expect(results.getByRole("status")).toHaveText("1 approved · 1 still pending · 1 skipped");
    const lines = results.getByRole("list", { name: "What Approve all did" });
    await expect(lines.getByRole("listitem").nth(0)).toContainText("Approved");
    await expect(lines.getByRole("listitem").nth(1)).toContainText("Still pending: memory/MEMORY.md changed since this proposal was created.");
    await expect(lines.getByRole("listitem").nth(2)).toContainText("Skipped: already handled");
    // The refused edit stays in the list and says why on its own card.
    await expect(page.locator(`#waiting-proposal-${second}`).getByRole("alert")).toContainText("Still pending: memory/MEMORY.md changed");
    await results.getByRole("button", { name: "Dismiss these results" }).click();
    await expect(results).toBeHidden();
    await expect(page.locator(`#waiting-proposal-${second}`).getByRole("alert")).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("waiting: Approve all past the server's cap goes in batches, oldest first, and reads as one answer", async ({ page }) => {
    const problems = await watch(page);
    const before = await (await page.request.get("/api/waiting")).json();
    const cap: number = before.approve_all_max;
    expect(cap).toBe(200);
    // Facts with no note of their own stand alone, so the section's Approve all covers them and the MEMORY.md group.
    const extra = Array.from({ length: cap + 3 }, (_, index) => ({
      type: "proposal", id: 50000 + index, kind: "memory_fact", label: "Memory fact", title: `Fact ${index + 1}`, text: `Fact ${index + 1}`,
    }));
    const data = { ...before, cards: [...before.cards, ...extra] };
    await page.route((url) => url.pathname === "/api/waiting", (route) => route.fulfill({ json: data }));
    const sent: number[][] = [];
    await page.route("**/api/waiting/approve-all", async (route) => {
      const ids: number[] = route.request().postDataJSON().ids;
      sent.push(ids);
      await route.fulfill({ json: { ...data, ok: true, message: `Approved ${ids.length}.`, approved: ids, failed: [], skipped: [] } });
    });
    await page.goto("/app/waiting");
    const ids = data.cards
      .filter((card: { type: string; kind?: string }) => card.type === "proposal" && (card.kind === "memory_edit" || card.kind === "memory_fact"))
      .map((card: { id: number }) => card.id)
      .sort((a: number, b: number) => a - b);
    // The section's Approve all names its scope, apart from the note group's.
    await page.getByRole("button", { name: `Approve all ${ids.length} in Memory (every memory edit and fact)` }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: `Approve ${ids.length}` }).click();
    const results = page.getByRole("region", { name: "Approve all" });
    await expect(results.getByRole("status")).toHaveText(`${ids.length} approved`);
    expect(sent).toEqual([ids.slice(0, cap), ids.slice(cap)]);
    expect(problems).toEqual([]);
  });

  test("memory import: paste the answer, check what changes before anything is filed, then land on its review", async ({ page }) => {
    const problems = await watch(page);
    const index = await (await page.request.get("/api/memory")).json();
    let filed: { service: string; filename: string } | null = null;
    // The preview is the server's own; the import is mocked so the shared preview keeps its proposals.
    await page.route("**/api/memory/import", async (route) => {
      filed = route.request().postDataJSON();
      const result = { facts: [{ text: "Has a dog called Pepper" }], duplicates: 1, rejected: 1, too_long: 0, ignored: 1, over_limit: 0 };
      const card = { id: 9001, service: "Claude", facts: [{ id: 9001, text: "Has a dog called Pepper" }] };
      await route.fulfill({
        json: { message: "Imported 1 fact from claude.", count: 1, result, imports: [...index.imports, card], edits: index.edits, organizing: 0, organizing_full: [], organizing_stuck: 0, organizing_disputed: [] },
      });
    });
    await page.goto("/app/memory");
    await page.getByRole("button", { name: "Import memories" }).click();
    const sheet = page.getByRole("dialog", { name: "Import memories" });
    await sheet.getByRole("combobox").click();
    await page.getByRole("option", { name: "Claude" }).click();
    await expect(sheet.getByText("send it to Claude")).toBeVisible();
    const check = sheet.getByRole("button", { name: "Check what changes" });
    await expect(check).toBeDisabled();
    await sheet.getByRole("textbox", { name: "The assistant's answer" }).fill(
      "Here is what I remember:\n- Prefers tea to coffee\n- [pets] Has a dog called Pepper\n- Plays the trumpet\n",
    );
    await check.click();
    const step = sheet.getByRole("region", { name: "Check what changes" });
    // The result often lands below the fold on a phone: its step comes into view, its heading takes the focus, and a
    // screen reader hears what it found.
    await expect(step.getByRole("heading", { name: "Check what changes" })).toBeFocused();
    await expect(sheet.getByRole("status")).toHaveText("1 new fact to add, some left out. See step 3.");
    await expect(step).toContainText("1 new fact will wait for your review");
    // A fact the owner rejected from an earlier import stays out, and the sheet says why.
    await expect(step).toContainText("1 fact you rejected before, in an earlier import");
    await expect(step.getByRole("region", { name: "New facts" })).toHaveText(/Has a dog called Pepper/);
    await expect(step).toContainText("1 fact already known");
    await expect(step).toContainText("1 line that isn't a fact");
    // Changing the answer makes the check stale.
    await sheet.getByRole("textbox", { name: "The assistant's answer" }).press("End");
    await sheet.getByRole("textbox", { name: "The assistant's answer" }).press("Space");
    await expect(step).toBeHidden();
    await check.click();
    expect(filed).toBeNull();
    await sheet.getByRole("button", { name: "Add 1 fact for review" }).click();
    expect(filed).toMatchObject({ service: "claude", filename: "pasted.txt" });
    await expect(sheet.getByRole("status")).toContainText("1 fact waits for your review");
    await sheet.getByRole("button", { name: "Review them" }).click();
    await expect(sheet).toBeHidden();
    await expect(page.locator("#memory-import-9001")).toBeFocused();
    await expect(page.locator("#memory-import-9001")).toContainText("Has a dog called Pepper");
    expect(problems).toEqual([]);
  });

  test("access page: masked saved logins, desktop permissions, approvals history and secret entry form", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system/access");
    await expect(page.getByRole("heading", { level: 1, name: "Access" })).toBeVisible();
    const savedList = page.getByRole("list", { name: "Saved logins" });
    await expect(savedList.getByText("library.example.org")).toBeVisible();
    await expect(savedList.getByText("re***")).toBeVisible();
    // Plaintext password must never appear in the rendered page.
    expect(await page.content()).not.toContain("preview-only-password");
    // Login form password field uses autocomplete="off" (not "new-password").
    await page.getByRole("button", { name: "Add login" }).click();
    await expect(page.locator("#login-password")).toHaveAttribute("autocomplete", "off");
    await page.getByRole("button", { name: "Cancel" }).first().click();
    // Check accessibility on Saved logins tab.
    const axe1 = await new AxeBuilder({ page }).analyze();
    expect(axe1.violations).toEqual([]);

    // Permissions tab: all 5 actions + per-site rule.
    await page.getByRole("tab", { name: "Permissions" }).click();
    for (const label of ["Visit unfamiliar sites", "Fill saved logins", "Download files from desktop", "Upload files", "Background work"]) {
      await expect(page.getByText(label, { exact: true }).first()).toBeVisible();
    }
    await expect(page.getByRole("list", { name: "Per-site permissions" })).toContainText("library.example.org");
    const axe2 = await new AxeBuilder({ page }).analyze();
    expect(axe2.violations).toEqual([]);

    // History tab: newest-first audit rows.
    await page.getByRole("tab", { name: "Approvals history" }).click();
    await expect(page.getByRole("list", { name: "Approvals history" })).toContainText("itinerary.pdf");
    const axe3 = await new AxeBuilder({ page }).analyze();
    expect(axe3.violations).toEqual([]);

    // E101 one-time secret entry form (/app/secret#t=...): scrubs fragment from URL and renders form.
    await page.route("**/api/secrets/request/lookup", async (route) => {
      await route.fulfill({
        json: {
          ok: true,
          request: {
            id: 77,
            label: "Weather API key",
            reason: "For the local forecast",
            target: "secret",
            target_key: "weather_api",
            created_at: "2026-11-22T20:20:00+00:00",
            expires_at: "2026-11-22T20:35:00+00:00",
            overwrites_existing: false,
          },
        },
      });
    });
    await page.goto("/app/secret#t=preview-secret-token");
    await expect(page.getByRole("heading", { level: 1, name: "Enter secret" })).toBeVisible();
    await expect(page.getByText("Weather API key")).toBeVisible();
    // Fragment token must be scrubbed from the URL bar.
    expect(page.url()).not.toContain("preview-secret-token");
    // Query-string ?t= must NOT be accepted (directs to Waiting for you fallback instead).
    await page.goto("/app/secret?t=leaked-query-token");
    await expect(page.getByText("Request unavailable")).toBeVisible();
    await expect(page.getByRole("link", { name: "Open Waiting for you" })).toBeVisible();
    expect(page.url()).not.toContain("leaked-query-token");
    const axe4 = await new AxeBuilder({ page }).analyze();
    expect(axe4.violations).toEqual([]);
    expect(problems).toEqual([]);
  });

  test("w8b: the sidebar keeps the destinations and Waiting for you, and no subtitle or Workspace list", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/work/reminders");
    const nav = page.getByRole("navigation", { name: "Main" });
    await expect(page.getByText("Quiet orbit")).toHaveCount(0);
    await expect(nav.getByRole("heading", { name: "Workspace" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: /^Reminders/ })).toHaveCount(0); // Today's own tabs reach it
    const waitingLink = nav.getByRole("link", { name: /^Waiting for you/ });
    await expect(waitingLink).toHaveAccessibleName(/^Waiting for you \d+ waiting$/);
    await waitingLink.click();
    await expect(page).toHaveURL(/\/app\/waiting$/);
    await expect(waitingLink).toHaveAttribute("aria-current", "page");
    await expect(nav.getByRole("link", { name: "Chat", exact: true })).not.toHaveAttribute("aria-current", /.+/);
    expect(problems).toEqual([]);
  });

  test("stage 1: the dashboard opens on Chat, Today keeps its own place, and the old Talk address forwards", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app");
    const nav = page.getByRole("navigation", { name: "Main" });
    // Four destinations, chat first, and Waiting for you at the foot.
    await expect(nav.getByRole("listitem")).toHaveText(["Chat", "Today", "Library", "Settings"]);
    await expect(nav.getByRole("link", { name: "Chat", exact: true })).toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toBeVisible();
    await expect(page).toHaveTitle("Dom");
    // Chat's own tabs: Talk and every chat's settings.
    const chatTabs = page.getByRole("navigation", { name: "Chat pages" });
    await expect(chatTabs.getByRole("link", { name: "Talk" })).toHaveAttribute("aria-current", "page");
    await chatTabs.getByRole("link", { name: "Chats" }).click();
    await expect(page).toHaveURL(/\/app\/chats$/);
    await expect(page.getByRole("heading", { level: 1, name: "Chats" })).toBeFocused();
    await expect(nav.getByRole("link", { name: "Chat", exact: true })).toHaveAttribute("aria-current", "location");
    // Today, with what Dom is doing for you beside it.
    await nav.getByRole("link", { name: "Today", exact: true }).click();
    await expect(page).toHaveURL(/\/app\/today$/);
    await expect(page.getByRole("heading", { level: 1, name: "Good evening." })).toBeFocused();
    await expect(page.getByRole("navigation", { name: "Today pages" }).getByRole("link")).toHaveText(["Today", "Tasks", "Reminders", "Jobs", "Own work"]);
    await expect(page).toHaveTitle("Today · Dom");
    // Library holds what Dom keeps, and Settings what other chats may know.
    await page.goto("/app/work/briefs");
    await expect(nav.getByRole("link", { name: "Library", exact: true })).toHaveAttribute("aria-current", "location");
    await page.goto("/app/memory/activities");
    await expect(nav.getByRole("link", { name: "Settings", exact: true })).toHaveAttribute("aria-current", "location");
    // An old Talk link (a bookmark, Carried history from before) lands on the same conversation, query and all,
    // without a second history entry.
    await page.goto("/app/today");
    await page.goto("/app/talk?trace=1&turn=900");
    await expect(page).toHaveURL(/\/app\?trace=1&turn=900$/);
    await expect(page.getByRole("switch", { name: "Trace" })).toBeChecked();
    await page.goBack();
    await expect(page).toHaveURL(/\/app\/today$/);
    expect(problems).toEqual([]);
  });

  test("stage 1 phone: the menu lists the four destinations with their pages, and Talk keeps the whole screen", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    // The conversation has the room: Chat's tab strip is in the menu, not above the card.
    await expect(page.getByRole("navigation", { name: "Chat pages" })).toBeHidden();
    await page.getByRole("button", { name: /^Menu/ }).click();
    const sheet = page.getByRole("dialog");
    for (const [label, pages] of [
      ["Chat", ["Talk", "Chats"]],
      ["Today", ["Today", "Tasks", "Reminders", "Jobs", "Own work"]],
      ["Library", ["Memory", "Review", "World", "Briefs", "Files", "Media"]],
    ] as const) {
      await expect(sheet.getByRole("link", { name: label, exact: true }).first()).toBeVisible();
      for (const name of pages) await expect(sheet.getByRole("list", { name: `${label} pages` }).getByRole("link", { name: new RegExp(`^${name}`) })).toBeVisible();
    }
    await expect(sheet.getByRole("list", { name: "Chat pages" }).getByRole("link", { name: "Talk" })).toHaveAttribute("aria-current", "page");
    await sheet.getByRole("list", { name: "Today pages" }).getByRole("link", { name: "Today", exact: true }).click();
    await expect(sheet).toBeHidden();
    await expect(page.getByRole("heading", { level: 1, name: "Good evening." })).toBeFocused();
    expect(problems).toEqual([]);
  });

  test("w8b phone: a tab strip opens where it was, with the tab tapped in view, and never slides", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/system");
    const strip = () => page.getByRole("navigation", { name: "Settings pages" }).getByRole("list");
    // Swipe the strip along, then tap a tab that is in view: the next page's strip starts where this one was.
    await strip().evaluate((list) => (list.scrollLeft = 120));
    const before = await strip().evaluate((list) => list.scrollLeft);
    // Record every scroll position the new strip shows from its first frame, to catch a jump or a slide.
    await page.evaluate(() => {
      const seen: number[] = [];
      (window as unknown as { seen: number[] }).seen = seen;
      new MutationObserver(() => {
        const list = document.querySelector<HTMLElement>('nav[aria-label="Settings pages"] ul');
        if (list) seen.push(list.scrollLeft);
      }).observe(document.body, { childList: true, subtree: true });
      const frame = () => {
        const list = document.querySelector<HTMLElement>('nav[aria-label="Settings pages"] ul');
        if (list) seen.push(list.scrollLeft);
        if (seen.length < 40) requestAnimationFrame(frame);
      };
      requestAnimationFrame(frame);
    });
    await strip().getByRole("link", { name: "Spend" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Spend" })).toBeVisible();
    await page.waitForTimeout(400);
    const seen = await page.evaluate(() => (window as unknown as { seen: number[] }).seen);
    expect(new Set(seen.slice(-30))).toEqual(new Set([before]));
    expect(await strip().evaluate((list) => list.scrollLeft)).toBe(before);
    // A tab out of view on arrival is brought in at once, before the page shows.
    await page.goto("/app/memory/world");
    await page.getByRole("navigation", { name: "Library pages" }).getByRole("list").evaluate((list) => (list.scrollLeft = 0));
    await page.goto("/app/work/library");
    // Review's count arrives after the page (it widens its tab); the strip brings Media back into view as it does.
    await page.waitForLoadState("networkidle");
    const work = page.getByRole("navigation", { name: "Library pages" }).getByRole("list");
    const [box, tab] = [await work.boundingBox(), await work.getByRole("link", { name: "Media" }).boundingBox()];
    expect(tab!.x + tab!.width).toBeLessThanOrEqual(box!.x + box!.width + 1);
    expect(problems).toEqual([]);
  });

  test("w8b phone: a tab brought into view on arrival stays in view when the strip narrows after", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/work/library");
    const work = page.getByRole("navigation", { name: "Library pages" }).getByRole("list");
    await expect(work.getByRole("link", { name: "Media" })).toHaveAttribute("aria-current", "page");
    // A classic scrollbar appearing once the page grows taller (desktop Linux, Windows) narrows the strip after the
    // tab was placed; the tab must be brought back into view.
    await page.setViewportSize({ width: viewports.phone.width - 30, height: viewports.phone.height });
    await page.waitForTimeout(200);
    const [box, tab] = [await work.boundingBox(), await work.getByRole("link", { name: "Media" }).boundingBox()];
    expect(tab!.x + tab!.width).toBeLessThanOrEqual(box!.x + box!.width + 1);
    expect(tab!.x).toBeGreaterThanOrEqual(box!.x - 1);
    expect(problems).toEqual([]);
  });

  test("w8b: Work tasks read as a short title, a status chip and the result, with delete in a row menu", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/work");
    const list = page.getByRole("group", { name: "Tasks, newest first" });
    const ids = await seeded(page);
    const row = list.getByRole("button", { name: /^Look up opening hours for the library/ });
    await expect(row).toContainText("Done");
    await expect(row).toContainText("The library opens at 9 am on weekdays.");
    await expect(list.getByRole("button", { name: /^Delete/ })).toHaveCount(0); // no bin on every row
    await expect(list.getByText("Own work", { exact: true })).toHaveCount(0);
    const menu = list.getByRole("button", { name: `Actions for desktop task ${ids.desk}` });
    await menu.focus();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: `Actions for desktop task ${ids.desk}` })).toBeVisible();
    await menu.press("Enter");
    await expect(page.getByRole("menuitem", { name: "Delete task" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menu")).toBeHidden();
    expect(problems).toEqual([]);
  });

  test("w8b: Your DM shows Talk's bubbles, and the (i) on Dom's names his turn's model, tokens and cost", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/chats");
    await page.getByRole("button", { name: "Messages in Your DM" }).click();
    const box = page.getByRole("region", { name: "Messages in Your DM, oldest first" });
    await expect(box.getByText("Are we still on for board games on Friday?")).toBeVisible();
    // The newest message is at the bottom, where the box starts.
    await expect.poll(() => box.evaluate((el) => Math.round(el.scrollHeight - el.scrollTop - el.clientHeight))).toBeLessThanOrEqual(1);
    await expect(box.locator("[title='Sent from the dashboard']")).toHaveCount(1);
    const glyph = box.getByRole("button", { name: /^About the turn that sent this/ }).last();
    await glyph.click();
    const tip = page.locator("[data-slot=tooltip-content]");
    await expect(tip).toContainText("example/chat-model");
    await expect(tip).toContainText("2,048 in, 1,536 cached, 96 out");
    await expect(tip).toContainText("$0.0004");
    expect(problems).toEqual([]);
  });

  test("w8b: the Memory file list filters by name, keeps its groups' headings and says when nothing matches", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory");
    const list = page.getByRole("navigation", { name: "Memory files" });
    const filter = list.getByRole("searchbox", { name: "Filter memory files" });
    await filter.fill("place");
    await expect(list.getByRole("heading", { name: /Places, projects and goals/ })).toBeVisible();
    await expect(list.getByRole("heading", { name: /Shared memory/ })).toHaveCount(0);
    await expect(list.getByRole("button", { name: "Place · the bakery" })).toBeVisible();
    await filter.fill("nothing like this");
    await expect(list.getByText("No files match")).toBeVisible();
    await filter.press("Escape");
    await expect(filter).toHaveValue("");
    await expect(list.getByRole("button", { name: "SOUL.md" })).toBeVisible();
    // The headings stick under the filter while the list scrolls inside its pane.
    const heading = list.getByRole("heading", { name: /Only in your DM/ });
    await expect(heading).toHaveCSS("position", "sticky");
    expect(problems).toEqual([]);
  });

  test("w8b: Access sections are the same underlined tabs as Settings", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system/access");
    const tabs = page.getByRole("tablist");
    await expect(tabs).toHaveAttribute("data-variant", "line");
    await page.getByRole("tab", { name: "Permissions" }).click();
    await expect(page.getByRole("tab", { name: "Permissions" })).toHaveAttribute("aria-selected", "true");
    const accessClass = await tabs.getAttribute("class");
    await page.goto("/app/system");
    expect(await page.getByRole("tablist").getAttribute("class")).toBe(accessClass);
    expect(problems).toEqual([]);
  });

  test("w8b phone: Talk fills the screen under its header, keeps Trace in reach and the composer at the bottom", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    const composer = page.getByRole("textbox", { name: "Message to Dom" });
    await expect(composer).toBeVisible();
    const send = (await page.getByRole("button", { name: "Send", exact: true }).boundingBox())!;
    expect(send.y + send.height).toBeLessThanOrEqual(viewports.phone.height);
    await expect(page.getByRole("switch", { name: "Trace" })).toBeInViewport();
    // Writing: the card takes the whole visible height, scrolled so the composer sits at its bottom edge.
    await composer.focus();
    await expect(page.getByRole("switch", { name: "Trace" })).toBeInViewport();
    const bottom = await composer.evaluate((el) => el.getBoundingClientRect().bottom);
    expect(bottom).toBeLessThanOrEqual(viewports.phone.height);
    expect(bottom).toBeGreaterThan(viewports.phone.height - 90);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewports.phone.width);
    await page.getByRole("button", { name: "Dom right now" }).click();
    await expect(page.getByRole("dialog", { name: "Dom right now" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("talk: Dom right now pairs the DM's presence with the DM's own activity, never another chat's", async ({ page }) => {
    const problems = await watch(page);
    // Dom asleep in the DM while a turn runs in a group: the global activity is "replying", the DM's is "asleep".
    await page.route("**/api/home", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.dm_presence = { ...data.dm_presence, state: "asleep" };
      data.activity = "replying";
      data.dm_activity = "asleep";
      await route.fulfill({ response, json: data });
    });
    for (const viewport of [viewports.phone, viewports.desktop]) {
      await page.setViewportSize(viewport);
      await page.goto("/app");
      let panel = page.getByRole("complementary", { name: "Dom right now" });
      if (viewport === viewports.phone) {
        await page.getByRole("button", { name: "Dom right now" }).click();
        panel = page.getByRole("dialog", { name: "Dom right now" });
      }
      await expect(panel.getByText("Asleep", { exact: true })).toHaveCount(2);
      await expect(panel.getByText("Idle", { exact: true })).toHaveCount(0);
      await expect(panel.getByText("Thinking or replying", { exact: true })).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    }
    expect(problems).toEqual([]);
  });

  test("talk: with another chat open, Dom's status says it is his DM's and the view's note is an (i)", async ({ page }) => {
    const problems = await watch(page);
    for (const viewport of [viewports.phone, viewports.desktop]) {
      await page.setViewportSize(viewport);
      await page.goto("/app");
      await page.getByRole("combobox", { name: "Chat" }).click();
      await page.getByRole("option", { name: /Weekend crew/ }).click();
      await expect(page.getByRole("textbox", { name: "Note for Dom in Weekend crew" })).toBeEnabled();
      const about = page.getByRole("button", { name: "About this chat on Talk" });
      await expect(about).toBeVisible();
      await expect(page.getByText("Notes you add here only Dom sees.")).toHaveCount(0);  // folded into the glyph
      await about.focus();
      await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Notes you add here only Dom sees." })).toBeVisible();
      let panel = page.getByRole("complementary", { name: "Dom right now" });
      if (viewport === viewports.phone) {
        await page.getByRole("button", { name: "Dom right now" }).click();
        panel = page.getByRole("dialog", { name: "Dom right now" });
      }
      await expect(panel.getByRole("heading", { name: "Dom · in your DM" })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    }
    expect(problems).toEqual([]);
  });

  test("phone: Talk is exactly the visible height, the page never scrolls and the composer stays at the bottom", async ({ page }) => {
    const problems = await watch(page);
    // The phone at rest, then the height it has left with the keyboard up.
    for (const viewport of [viewports.phone, { width: viewports.phone.width, height: 480 }]) {
      await page.setViewportSize(viewport);
      await page.goto("/app");
      const composer = page.getByRole("textbox", { name: "Message to Dom" });
      await expect(composer).toBeVisible();
      await expect(page.getByRole("log", { name: "Conversation with Dom" }).getByRole("listitem").first()).toBeVisible();
      const fits = () => page.evaluate(() => document.documentElement.scrollHeight - window.innerHeight);
      expect(await fits()).toBeLessThanOrEqual(1);
      const bottom = await composer.evaluate((el) => el.getBoundingClientRect().bottom);
      expect(bottom).toBeLessThanOrEqual(viewport.height);
      expect(bottom).toBeGreaterThan(viewport.height - 90);
      // A swipe moves the conversation, not the page.
      await page.mouse.move(viewport.width / 2, 200);
      await page.mouse.wheel(0, 3000);
      expect(await page.evaluate(() => window.scrollY)).toBe(0);
      await expect(composer).toBeInViewport();
      // Writing and stopping leaves the page as it was: the card's bar back in view and nothing below the composer.
      await composer.focus();
      await composer.blur();
      await expect(page.getByRole("switch", { name: "Trace" })).toBeInViewport();
      expect(await fits()).toBeLessThanOrEqual(1);
    }
    expect(problems).toEqual([]);
  });

  test("chats: Your DM keeps each message's hidden text inside its own list, so the page never stretches", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app/chats");
    await page.getByRole("button", { name: "Messages in Your DM" }).click();
    const list = page.getByRole("region", { name: /^Messages in .*oldest first$/ });
    await expect(list).toBeVisible();
    // Screen-reader text is positioned absolutely: if the list is not its containing block it lands far down the page.
    // Its containing block (offsetParent) must be the list or inside it, so the list clips and scrolls it.
    const escaped = await list.evaluate((box) =>
      [...box.querySelectorAll<HTMLElement>(".sr-only")].filter((node) => !node.offsetParent || !box.contains(node.offsetParent)).length,
    );
    expect(escaped).toBe(0);
    expect(problems).toEqual([]);
  });

  test("talk: a file is attached and sent as a document, beside the photo button", async ({ page }) => {
    const problems = await watch(page);
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/api/talk/send", async (route) => {
      bodies.push(route.request().postDataJSON());
      await route.fulfill({ json: { msg_id: 1 } });
    });
    await page.goto("/app");
    await expect(page.getByRole("button", { name: "Attach a photo" })).toBeVisible();
    const attach = page.getByRole("button", { name: "Attach a file" });
    await attach.hover();
    await expect(page.locator("[data-slot=tooltip-content]").filter({ hasText: "Attach a file" })).toBeVisible();
    const pdf = Buffer.from("%PDF-1.4\nfictional\n%%EOF\n");
    await page.getByLabel("File to send").setInputFiles({ name: "notes.pdf", mimeType: "application/pdf", buffer: pdf });
    await expect(page.getByText("Attached notes.pdf")).toBeVisible();
    await page.getByRole("textbox", { name: "Message to Dom" }).fill("what is in this?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]).toEqual({ text: "what is in this?", file: pdf.toString("base64"), name: "notes.pdf" });
    await expect(page.getByText("Attached notes.pdf")).toHaveCount(0);
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toHaveValue("");
    // A file over the Telegram document limit is refused before anything is sent.
    await page.getByLabel("File to send").setInputFiles({ name: "huge.bin", mimeType: "application/octet-stream", buffer: Buffer.alloc(20_000_001) });
    await expect(page.getByRole("alert")).toHaveText("That file is over 20 MB.");
    await expect(page.getByRole("button", { name: "Send", exact: true })).toBeDisabled();
    expect(bodies).toHaveLength(1);
    expect(problems).toEqual([]);
  });

  test("talk: owner commands send cleanly without a toast and show their reply in the log", async ({ page }) => {
    const problems = await watch(page);
    const bodies: Record<string, unknown>[] = [];
    let polled = false;
    await page.route("**/api/talk/send", async (route) => {
      bodies.push(route.request().postDataJSON());
      polled = true;
      await route.fulfill({ json: { msg_id: 99, command: true } });
    });
    await page.route("**/api/talk?after=*", async (route) => {
      if (!polled) {
        await route.continue();
        return;
      }
      const res = await route.fetch();
      const data = await res.json();
      const base = (data.messages?.at(-1)?.id ?? 100) + 1;
      await route.fulfill({
        json: {
          ...data,
          typing: false,
          messages: [
            ...(data.messages ?? []),
            { id: base, msg_id: 99, kind: "message", mine: false, who: "You", text: "/wake", at: "2026-12-01T12:00:00Z", origin: "dashboard", edited: false, media: null },
            { id: base + 1, msg_id: null, kind: "message", mine: true, who: "Dom", text: "Dom is up.", at: "2026-12-01T12:00:01Z", origin: null, edited: false, media: null },
          ],
        },
      });
    });
    await page.goto("/app");
    const draft = page.getByRole("textbox", { name: "Message to Dom" });
    await draft.fill("/wake");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]).toEqual({ text: "/wake" });
    await expect(draft).toHaveValue("");
    await expect(page.getByText("Commands work in Telegram.")).toHaveCount(0);
    const log = page.getByRole("log", { name: "Conversation with Dom" });
    await expect(log.getByText("/wake")).toBeVisible();
    await expect(log.getByText("Dom is up.")).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("w8b: one conversation about soul and world opens from SOUL.md, WORLD.md and the World page", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory/world");
    await page.getByRole("link", { name: "Talk to Dom about his world" }).click();
    await expect(page).toHaveURL(/\/app\/memory\?talk=world&from=world$/);
    await expect(page.getByRole("heading", { name: "Talk to Dom about his soul and world" })).toBeVisible();
    await expect(page.getByRole("tab", { name: "WORLD.md" })).toHaveAttribute("aria-selected", "true");
    await page.getByRole("button", { name: "World", exact: true }).click();
    await expect(page.getByRole("heading", { level: 1, name: "World" })).toBeVisible();
    // From the files themselves.
    for (const [file, path] of [["SOUL.md", "SOUL.md"], ["WORLD.md", "memory/WORLD.md"]] as const) {
      await page.goto(`/app/memory?file=${path}`);
      await page.getByRole("button", { name: "Talk it over with Dom" }).click();
      await expect(page.getByRole("tab", { name: file })).toHaveAttribute("aria-selected", "true");
      await expect(page.getByRole("button", { name: "Files", exact: true })).toBeVisible();
    }
    expect(problems).toEqual([]);
  });

  test("v0.9.0: a native select leaves room for its chevron inside the box", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/waiting");
    for (const name of ["Kind", "Source"]) {
      const select = page.getByRole("combobox", { name, exact: true });
      await expect(select).toBeVisible();
      // The browser's own arrow sits on the border; the app draws its own, inset like a picker's.
      await expect(select).toHaveCSS("appearance", "none");
      const box = (await select.boundingBox())!;
      const chevron = (await select.locator("xpath=following-sibling::*[local-name()='svg'][1]").boundingBox())!;
      expect(box.x + box.width - (chevron.x + chevron.width)).toBeGreaterThanOrEqual(10);
      const padding = await select.evaluate((el) => parseFloat(getComputedStyle(el).paddingRight));
      expect(padding).toBeGreaterThanOrEqual(chevron.width + 12);
    }
    expect(problems).toEqual([]);
  });

  test("v0.9.0: Services has one (i) by its heading, and every card ends in the same action bar", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const heading = page.getByRole("heading", { name: "Services", level: 2 });
    await expect(heading).toBeVisible();
    await expect(heading.locator("xpath=..").getByRole("button")).toHaveCount(1);
    const about = heading.locator("xpath=..").getByRole("button", { name: "About services" });
    await about.click();
    // The zero-data-retention note lives in that one glyph.
    await expect(page.locator("[data-slot=tooltip-content]")).toContainText("Zero data retention is recommended");
    await page.keyboard.press("Escape");
    // Each card: its actions in a bar at the bottom, the cards in a row as tall as each other.
    const cards = page.locator("[data-service-card]");
    expect(await cards.count()).toBeGreaterThanOrEqual(4);
    const bottoms: number[] = [];
    for (const card of await cards.all()) {
      const bar = card.locator(":scope > [data-service-actions]");
      await expect(bar).toHaveCount(1);
      const cardBox = (await card.boundingBox())!;
      const barBox = (await bar.boundingBox())!;
      expect(Math.abs(cardBox.y + cardBox.height - (barBox.y + barBox.height))).toBeLessThanOrEqual(1);
      bottoms.push(Math.round(cardBox.y + cardBox.height));
    }
    // The first row (KLIPY and Local studio) ends level.
    expect(Math.abs(bottoms[0] - bottoms[1])).toBeLessThanOrEqual(1);
    // A switch that turns a service on sits in the card's header, right of its title, on every card that has one.
    const studio = cards.filter({ has: page.getByRole("heading", { name: "Local studio" }) });
    await expect(studio.locator("[data-service-head]").getByRole("switch", { name: "Use the studio" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("v0.9.0: the soul conversation shows Dom's edit once, the files are tabs and the frontmatter is hidden", async ({ page }) => {
    const problems = await watch(page);
    await cannedSoulReply(page);
    await page.goto("/app/memory");
    await page.getByRole("button", { name: "Talk to Dom about his soul and world" }).first().click();
    const tabs = page.getByRole("tablist", { name: "File shown" });
    await expect(tabs.getByRole("tab", { name: "SOUL.md" })).toHaveAttribute("aria-selected", "true");
    const panel = page.getByRole("tabpanel", { name: "SOUL.md" });
    await expect(panel.getByRole("heading", { name: "How he talks" })).toBeVisible();
    await expect(panel).not.toContainText("traits:");
    await page.getByRole("textbox", { name: "Message to Dom" }).fill("Would you mention board games?");
    await page.keyboard.press("Enter");
    await expect(page.getByText("Proposed change to SOUL.md")).toBeVisible();
    // The edit is decided in the conversation; Review doesn't repeat it there.
    await expect(page.getByRole("group", { name: "Proposed changes" }).filter({ hasText: "and board games" })).toHaveCount(1);
    await tabs.getByRole("tab", { name: "WORLD.md" }).click();
    await expect(tabs.getByRole("tab", { name: "WORLD.md" })).toHaveAttribute("aria-selected", "true");
    // Back on the files it is not in the notes, and Review lists the waiting edit again.
    await page.getByRole("button", { name: "Files", exact: true }).click();
    await expect(page.getByRole("group", { name: "Proposed changes" })).toHaveCount(0);
    await page.getByRole("link", { name: /^Review/ }).click();
    await expect(page.getByRole("group", { name: "Mention that Dom enjoys board games" })).toBeVisible();
    // A file's own preview hides the frontmatter too; its source keeps it.
    await page.goto("/app/memory?file=SOUL.md");
    await expect(page.getByRole("tabpanel")).toContainText("Dom likes quiet evenings");
    await expect(page.getByRole("tabpanel")).not.toContainText("traits:");
    await page.getByRole("tab", { name: "Edit" }).click();
    await expect(page.getByRole("textbox", { name: "SOUL.md" })).toHaveValue(/^---\nname: Dom\ntraits:/);
    expect(problems).toEqual([]);
  });

  test("v0.9.0: Memory's sidebar groups fold, and stay folded while the page is open", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/memory");
    const list = page.getByRole("navigation", { name: "Memory files" });
    const people = list.getByRole("button", { name: /^People/ });
    await expect(people).toHaveAttribute("aria-expanded", "true");
    await expect(list.getByRole("button", { name: "river", exact: true })).toBeVisible();
    await people.click();
    await expect(people).toHaveAttribute("aria-expanded", "false");
    await expect(list.getByRole("button", { name: "river", exact: true })).toBeHidden();
    // Filtering opens every group with a match; clearing it folds the group back.
    await list.getByRole("searchbox", { name: "Filter memory files" }).fill("river");
    await expect(list.getByRole("button", { name: "river", exact: true })).toBeVisible();
    // While a filter shows every match, a group's heading is only a heading: no fold control that would do nothing.
    await expect(list.getByRole("heading", { name: /^People/ })).toBeVisible();
    await expect(people).toHaveCount(0);
    await list.getByRole("searchbox", { name: "Filter memory files" }).fill("");
    await expect(list.getByRole("button", { name: "river", exact: true })).toBeHidden();
    await expect(people).toHaveAttribute("aria-expanded", "false");
    await people.click();
    await expect(list.getByRole("button", { name: "river", exact: true })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("v0.9.0 desktop: Memory's header scrolls away, then its bar pins and the panes fill the screen", async ({ page }) => {
    // A short screen, so the file list is longer than its pane.
    await page.setViewportSize({ width: 1280, height: 640 });
    const problems = await watch(page);
    await page.goto("/app/memory");
    const bar = page.locator("[data-pinned-bar]");
    await expect(bar.getByRole("link", { name: "World" })).toBeVisible();
    await expect(bar.getByRole("button", { name: "Import memories" })).toBeVisible();
    const list = page.getByRole("navigation", { name: "Memory files" });
    // At first the panes can't scroll on their own: a wheel over the list moves the page, and the header goes.
    await list.hover();
    await page.mouse.wheel(0, 2000);
    await expect.poll(async () => Math.abs(Math.round((await bar.boundingBox())!.y))).toBe(0);
    await expect(page.getByRole("heading", { level: 1, name: "Memory" })).not.toBeInViewport();
    // Pinned: the list reaches the bottom of the screen and scrolls inside; the page goes no further.
    const box = (await list.boundingBox())!;
    expect(Math.round(box.y + box.height)).toBeLessThanOrEqual(640);
    expect(Math.round(box.y + box.height)).toBeGreaterThan(600);
    const pageY = await page.evaluate(() => window.scrollY);
    await page.mouse.wheel(0, 400);
    await expect.poll(() => list.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
    expect(await page.evaluate(() => window.scrollY)).toBe(pageY);
    // Back up: the list scrolls to its top, then the header comes back.
    await page.mouse.wheel(0, -4000);
    await page.mouse.wheel(0, -4000);
    await expect(page.getByRole("heading", { level: 1, name: "Memory" })).toBeInViewport();
    expect(problems).toEqual([]);
  });

  test("v0.9.0 desktop: Files pins its folder bar and shows the preview beside the list", async ({ page }) => {
    const problems = await watch(page);
    await page.goto("/app/work/files");
    const bar = page.locator("[data-pinned-bar]");
    await expect(bar.getByRole("navigation", { name: "Folder" })).toBeVisible();
    await page.getByRole("button", { name: "notes.md", exact: true }).click();
    const list = page.getByRole("list", { name: "Files and folders" });
    const preview = page.getByRole("region", { name: /^Preview of/ });
    const [a, b] = [(await list.boundingBox())!, (await preview.boundingBox())!];
    expect(b.x).toBeGreaterThan(a.x + a.width - 1);
    await page.mouse.move(a.x + 10, a.y + 10);
    await page.mouse.wheel(0, 2000);
    await expect.poll(async () => Math.abs(Math.round((await bar.boundingBox())!.y))).toBe(0);
    expect(problems).toEqual([]);
  });

  test("v0.9.0 phone: Talk gives the conversation the screen: no page header above the card", async ({ page }) => {
    await page.setViewportSize(viewports.phone);
    const problems = await watch(page);
    await page.goto("/app");
    const card = page.locator("[data-talk-card]");
    await expect(card).toBeVisible();
    // Under the shell's one slim line, the card starts: the title lives in the card's own bar.
    expect((await card.boundingBox())!.y).toBeLessThanOrEqual(64);
    await expect(card.getByRole("combobox", { name: "Chat" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("v0.9.0: Talk opens another chat as lines, with its traces, and adds a note to its context", async ({ page }) => {
    const problems = await watch(page);
    const notes: Record<string, unknown>[] = [];
    await page.route("**/api/talk/note", async (route) => {
      notes.push(route.request().postDataJSON());
      await route.continue();
    });
    await page.goto("/app");
    const picker = page.getByRole("combobox", { name: "Chat" });
    await picker.click();
    await page.getByRole("option", { name: /Weekend crew/ }).click();
    await expect(page).toHaveURL(/chat=-?\d+/);
    const log = page.getByRole("log", { name: "Conversation in Weekend crew" });
    await expect(log).toBeVisible();
    // Not the DM: no message composer, a note composer instead.
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toHaveCount(0);
    const note = page.getByRole("textbox", { name: "Note for Dom in Weekend crew" });
    await note.fill("Alex's birthday is on Friday.");
    await page.getByRole("button", { name: "Add the note" }).click();
    await expect.poll(() => notes.length).toBe(1);
    await expect(log.getByText("The owner added a note on the dashboard: Alex's birthday is on Friday.")).toBeVisible();
    await expect(note).toHaveValue("");
    // Trace works for this chat too.
    await page.getByRole("switch", { name: "Trace" }).click();
    await expect(page).toHaveURL(/trace=1/);
    // Back to the DM: the composer returns.
    await picker.click();
    await page.getByRole("option", { name: "Your DM" }).click();
    await expect(page.getByRole("textbox", { name: "Message to Dom" })).toBeVisible();
    await expect(page.getByRole("log", { name: "Conversation with Dom" })).toBeVisible();
    expect(problems).toEqual([]);
  });

  test("v0.9.0: while another chat loads, the composer is off and nothing goes to the DM or the wrong chat", async ({ page }) => {
    const problems = await watch(page);
    const sends: unknown[] = [];
    const notes: Record<string, unknown>[] = [];
    await page.route("**/api/talk/send", async (route) => {
      sends.push(route.request().postDataJSON());
      await route.fulfill({ json: { msg_id: 1 } });
    });
    await page.route("**/api/talk/note", async (route) => {
      notes.push(route.request().postDataJSON());
      await route.fulfill({ json: { message: "Noted.", id: 1 } });
    });
    await page.goto("/app");
    const draft = page.getByRole("textbox", { name: "Message to Dom" });
    await draft.fill("Only for my DM");
    // The group's history is slow: held until the test lets it through.
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route(/\/api\/talk\?chat=-\d+&?$/, async (route) => {
      await held;
      await route.continue();
    });
    const picker = page.getByRole("combobox", { name: "Chat" });
    await picker.click();
    await page.getByRole("option", { name: /Weekend crew/ }).click();
    await expect(page).toHaveURL(/chat=-?\d+/);
    // The DM's composer can't send while the group loads: Enter in it, or the form submitted, sends nothing.
    await expect(draft).toBeDisabled();
    await draft.evaluate((node: HTMLTextAreaElement) => node.focus());
    await page.keyboard.press("Enter");
    await draft.evaluate((node: HTMLTextAreaElement) => node.form!.requestSubmit());
    await page.waitForTimeout(300);
    expect(sends).toEqual([]);
    release();
    const note = page.getByRole("textbox", { name: "Note for Dom in Weekend crew" });
    await expect(note).toBeEnabled();
    expect(sends).toEqual([]);
    // Now switch back to the DM, slowly: the group's note composer can't add the note to either chat meanwhile.
    await note.fill("For the group only");
    let releaseDm!: () => void;
    const heldDm = new Promise<void>((resolve) => (releaseDm = resolve));
    await page.route(/\/api\/talk(\?(trace=1)?)?$/, async (route) => {
      await heldDm;
      await route.continue();
    });
    await picker.click();
    await page.getByRole("option", { name: "Your DM" }).click();
    await expect(note).toBeDisabled();
    await note.evaluate((node: HTMLTextAreaElement) => node.form!.requestSubmit());
    await page.waitForTimeout(300);
    expect(notes).toEqual([]);
    releaseDm();
    await expect(draft).toBeEnabled();
    await expect(draft).toHaveValue("Only for my DM");
    expect(sends).toEqual([]);
    expect(problems).toEqual([]);
  });

  test("the orbit is still under reduced motion", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/app/gallery");
    const names = await page.locator("svg.orbit .gimbal").evaluateAll((nodes) =>
      nodes.map((node) => getComputedStyle(node).animationName),
    );
    expect(names.length).toBeGreaterThan(0);
    expect(new Set(names)).toEqual(new Set(["none"]));
  });
});

// A fact that is one long link wraps inside the import's check instead of pushing the sheet sideways on a phone.
for (const scheme of ["dark", "light"] as const) {
  test.describe(`memory import at phone size, ${scheme}`, () => {
    // Under reduced motion the check's step jumps into view at once, so the capture never catches it mid-scroll.
    test.use({ viewport: viewports.phone, colorScheme: scheme, reducedMotion: "reduce" });

    test(`memory import: a long link wraps in the check (${scheme})`, async ({ page }) => {
      const problems = await watch(page);
      await page.goto("/app/memory");
      await page.getByRole("button", { name: "Import memories" }).click();
      const sheet = page.getByRole("dialog", { name: "Import memories" });
      await sheet.getByRole("textbox", { name: "The assistant's answer" }).fill(
        "- Keeps the trail map at https://maps.example.org/trails/coastal-loop/sections/north-headland-to-harbour-viewpoint?layers=elevation,water-stops,shelters\n" +
          "- Says Supercalifragilisticexpialidociousnessesbutlongerstill when a plan works out\n",
      );
      await sheet.getByRole("button", { name: "Check what changes" }).click();
      const step = sheet.getByRole("region", { name: "Check what changes" });
      await expect(step.getByRole("heading", { name: "Check what changes" })).toBeFocused();
      await expect(step).toContainText("2 new facts will wait for your review");
      const facts = step.getByRole("region", { name: "New facts" });
      // Nothing in the sheet is wider than the sheet.
      expect(await facts.evaluate((box) => box.scrollWidth - box.clientWidth)).toBeLessThanOrEqual(0);
      expect(await sheet.evaluate((box) => box.scrollWidth - box.clientWidth)).toBeLessThanOrEqual(0);
      await page.evaluate(() => document.fonts.ready);
      await expect(sheet).toHaveScreenshot(`memory-import-long-phone-${scheme}.png`);
      expect(problems).toEqual([]);
    });
  });
}

// Approved facts that wait: the line names the full notes (each opens its note) and Try again frees what is held.
for (const scheme of ["dark", "light"] as const) {
  for (const [device, viewport] of Object.entries(viewports)) {
    test.describe(`memory organizing ${device} ${scheme}`, () => {
      test.use({ viewport, colorScheme: scheme });

      test(`memory: an entity note can grow past its soft limit (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        await page.goto("/app/memory?file=memory/places/the-harbour-cafe.md");
        const edit = page.getByRole("tab", { name: "Edit", exact: true });
        await edit.click();
        const text = page.locator("#memory-text");
        const save = page.getByRole("button", { name: "Save changes" });
        const details = [
          "- The cafe has blue chairs and looks out over the harbour.",
          "- The counter opens early on weekdays and serves oat milk.",
          "- The sheltered benches are a good place to wait for the ferry.",
        ].join("\n") + "\n";
        await text.fill(details.repeat(9));
        await expect(save).toBeEnabled();
        const counter = page.locator("#memory-count");
        await expect(counter).toContainText("2,800 characters");
        await expect(counter).toContainText("older lines");
        await save.scrollIntoViewIfNeeded();
        await expect(counter).toBeInViewport();
        await expect(save).toBeInViewport();
        await text.evaluate((editor: HTMLTextAreaElement) => {
          editor.blur();
          editor.scrollTop = 0;
        });
        await page.evaluate(() => document.fonts.ready);
        await expect(page).toHaveScreenshot(`memory-room-edit-${device}-${scheme}.png`);
        await text.fill(details.repeat(16));
        await expect(save).toBeDisabled();
        await expect(problems).toEqual([]);
      });

      test(`memory: a recovery flag alone counts and can be settled without editing (${device} ${scheme})`, async ({ page }) => {
        const index = await (await page.request.get("/api/memory")).json();
        const file = "memory/places/the-bakery.md";
        const note = await (await page.request.get(`/api/memory/file?file=${file}`)).json();
        const doctor = { ...index.doctor, needs_look: [file] };
        await page.route("**/api/memory", (route) => route.fulfill({ json: {
          ...index, doctor, imports: [], edits: [], organizing_disputed: [], organizing_stuck: 0, organizing_full: [],
        } }));
        let saved = false;
        await page.route("**/api/memory/save", (route) => {
          expect(route.request().postDataJSON()).toEqual({ file, version: note.version, content: note.content });
          saved = true;
          return route.fulfill({ json: { ...note, message: "Saved the note." } });
        });
        await page.route("**/api/memory/doctor", (route) =>
          route.fulfill({ json: { ...doctor, needs_look: saved ? [] : [file] } }),
        );
        await page.goto("/app/memory/review");
        const memoryNav = page.getByRole("navigation", { name: "Library pages" });
        const review = memoryNav.getByRole("link", { name: "Review 1 need you", exact: true });
        await expect(review).toBeVisible();
        const health = page.getByRole("region", { name: "Memory health" });
        await health.getByRole("button", { name: "places/the-bakery.md" }).click();
        await page.getByRole("tab", { name: "Edit", exact: true }).click();
        await page.getByRole("button", { name: "Save unchanged" }).click();
        await expect(page.getByText("Saved the note.")).toBeVisible();
        await memoryNav.getByRole("link", { name: "Review", exact: true }).click();
        await expect(health).not.toContainText("Needs a look");
        await expect(health).toContainText("Almost full");
        expect(saved).toBe(true);
      });

      test(`memory: facts waiting for room in full notes, and Try again (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        const index = await (await page.request.get("/api/memory")).json();
        const held = {
          organizing: 7,
          organizing_full: [{ file: "private/NOTES.md", count: 3 }, { file: "private/USER.md", count: 2 }],
          organizing_stuck: 1,
          organizing_disputed: [],
        };
        await page.route("**/api/memory", (route) => route.fulfill({ json: { ...index, ...held } }));
        let retried = 0;
        await page.route("**/api/memory/organize-retry", async (route) => {
          retried += 1;
          expect(route.request().postDataJSON()).toEqual({});
          await route.fulfill({
            json: {
              message: "Dom will try them again at his next downtime.", imports: index.imports, edits: index.edits,
              organizing: 7, organizing_full: [], organizing_stuck: 0, organizing_disputed: [],
            },
          });
        });
        await page.goto("/app/memory/review");
        const status = page.getByRole("status").filter({ hasText: "wait to be organized" });
        await expect(status).toContainText("7 approved facts wait to be organized into your notes.");
        await expect(status).toContainText("5 wait for room: private/NOTES.md and private/USER.md are full.");
        await expect(status).toContainText("1 couldn't be placed after 3 tries.");
        const box = status.locator("..");
        expect(await box.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
        await page.evaluate(() => document.fonts.ready);
        await expect(box).toHaveScreenshot(`memory-organizing-${device}-${scheme}.png`);
        await box.getByRole("button", { name: "Try again" }).click();
        await expect(page.getByText("Dom will try them again at his next downtime.")).toBeVisible();
        expect(retried).toBe(1);
        await expect(status).not.toContainText("wait for room");
        await expect(box.getByRole("button", { name: "Try again" })).toHaveCount(0);
        expect(problems).toEqual([]);
      });

      test(`memory: a failed check shows on the health line with its time and reason (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        await page.clock.setFixedTime(PREVIEW_NOW);
        const index = await (await page.request.get("/api/memory")).json();
        const failed_at = new Date(PREVIEW_NOW.getTime() - 40 * 60_000).toISOString();
        const doctor = { ...index.doctor, failed_at, failure: "the notes folder is not readable" };
        await page.route("**/api/memory", (route) => route.fulfill({ json: { ...index, doctor } }));
        await page.goto("/app/memory/review");
        const health = page.getByRole("region", { name: "Memory health" });
        await expect(health).toContainText("Last attempt failed 40 min. ago: the notes folder is not readable. He tries again at his next downtime.");
        await expect(health.locator(`time[datetime="${failed_at}"]`)).toBeVisible();
        expect(await health.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
        await page.evaluate(() => document.fonts.ready);
        // The cards above can put this region at a fractional y position. Align the crop to a whole pixel.
        await health.evaluate((el) => {
          const top = el.getBoundingClientRect().top;
          el.style.position = "relative";
          el.style.top = `${Math.round(top) - top}px`;
        });
        await expect(health).toHaveScreenshot(`memory-health-failed-${device}-${scheme}.png`);
        expect(problems).toEqual([]);
      });

      test(`memory: facts Dom thinks are already in your notes wait for It's there or Add it (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        const index = await (await page.request.get("/api/memory")).json();
        const disputed = [
          { id: "a1", text: "Has a dog named Rex", file: "private/NOTES.md", line: "Has a dog" },
          {
            id: "b2",
            text: "Takes the 07:40 ferry to the harbour office on weekdays, and the 18:10 back unless the crossing is cancelled",
            file: "memory/places/harbour-office-and-the-long-coastal-walk.md",
            line: "Commutes by ferry",
          },
          { id: "c3", text: "Plays the cello", file: "", line: "" },
          { id: "d4", text: "Swims on Fridays", file: "", line: "Goes to the pool" },
        ];
        const answer = (left: typeof disputed, message: string) => ({
          message, imports: index.imports, edits: index.edits, organizing: left.length, organizing_full: [], organizing_stuck: 0,
          organizing_disputed: left,
        });
        await page.route("**/api/memory", (route) => route.fulfill({ json: { ...index, ...answer(disputed, "") } }));
        const asked: { id: string; decision: string }[] = [];
        await page.route("**/api/memory/organize-disputed", async (route) => {
          const body = route.request().postDataJSON();
          asked.push(body);
          const left = disputed.filter((fact) => !asked.some((one) => one.id === fact.id));
          await route.fulfill({
            json: answer(left, body.decision === "there" ? "Taken off the queue." : "Dom will add it at his next downtime."),
          });
        });
        await page.goto("/app/memory/review");
        const list = page.getByRole("list", { name: /already in your notes/ });
        await expect(page.getByText("Dom thinks 4 are already in your notes.")).toBeVisible();
        await expect(list.getByRole("listitem")).toHaveCount(4);
        await expect(list.getByRole("listitem").nth(0)).toContainText("Dom pointed at “Has a dog” in private/NOTES.md");
        await expect(list.getByRole("listitem").nth(2)).toContainText("Dom didn't name the line.");
        await expect(list.getByRole("listitem").nth(3)).toContainText("Dom pointed at “Goes to the pool”, which isn't in your notes.");
        const box = page.getByRole("status").filter({ hasText: "wait to be organized" }).locator("..");
        expect(await box.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
        await page.evaluate(() => document.fonts.ready);
        await expect(box).toHaveScreenshot(`memory-disputed-${device}-${scheme}.png`);
        // A row's other buttons stay where they are while one row goes.
        const rex = list.getByRole("listitem").filter({ hasText: "Has a dog named Rex" });
        await rex.getByRole("button", { name: "It's there: Has a dog named Rex" }).click();
        await expect(page.getByText("Taken off the queue.")).toBeVisible();
        await expect(list.getByRole("listitem")).toHaveCount(3);
        await list.getByRole("button", { name: "Add it: Plays the cello" }).click();
        await expect(page.getByText("Dom will add it at his next downtime.")).toBeVisible();
        await expect(page.getByText("Dom thinks 2 are already in your notes.")).toBeVisible();
        expect(asked).toEqual([{ id: "a1", decision: "there" }, { id: "c3", decision: "add" }]);
        expect(problems).toEqual([]);
      });

      test(`work-jobs: read held message, edit waits-for-tomorrow rule, pause, preview, delete confirm and gone deep link (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        const base = await (await page.request.get("/api/work/jobs", { headers: { "Sec-Fetch-Site": "same-origin" } })).json();
        const enabledData = { ...base, enabled: true, setup: { jev: true, search: true } };
        const posted: { path: string; body: unknown }[] = [];

        await page.route("**/api/work/jobs", async (route) => {
          if (route.request().method() === "GET") await route.fulfill({ json: enabledData });
          else await route.fallback();
        });
        await page.route("**/api/work/jobs/pause", async (route) => {
          const body = route.request().postDataJSON();
          posted.push({ path: "pause", body });
          const next = {
            ...enabledData,
            jobs: enabledData.jobs.map((j: { id: string }) => (j.id === body.id ? { ...j, status: "paused", paused_reason: "owner", next_run: null } : j)),
          };
          await route.fulfill({ json: { ok: true, message: "Paused “Morning tech brief”.", ...next } });
        });
        await page.route("**/api/work/jobs/preview", async (route) => {
          const body = route.request().postDataJSON();
          posted.push({ path: "preview", body });
          await route.fulfill({
            json: { ok: true, state: "preview", text: "Preview brief: three headlines.", cost: 0.02, detail: "", ...enabledData },
          });
        });
        await page.route("**/api/work/jobs/delete", async (route) => {
          const body = route.request().postDataJSON();
          posted.push({ path: "delete", body });
          const next = { ...enabledData, jobs: enabledData.jobs.filter((j: { id: string }) => j.id !== body.id) };
          await route.fulfill({ json: { ok: true, message: "Deleted job “Morning tech brief”.", ...next } });
        });

        await page.goto("/app/work/jobs");
        await expect(page.getByText("Morning tech brief")).toBeVisible();
        await expect(page.getByText("Today's slot already ran — moved time starts Tomorrow 22:00.")).toBeVisible();

        // Reading the held message expands the paused job and reveals the held text.
        await page.getByRole("button", { name: "Read held message" }).click();
        await expect(page.getByText("Tap the voucher link to claim a free ebook before tonight.")).toBeVisible();

        // Edit on the already-run job shows the waits-for-tomorrow rule live when time is later today.
        await page.getByRole("button", { name: "Edit SGD/USD check" }).click();
        await expect(page.getByText("Today's slot already ran, so moving this to a later time today takes effect on the next scheduled day.")).toBeVisible();
        await page.getByRole("button", { name: "Cancel" }).click();

        // Preview shows output inline without delivering.
        await page.getByRole("button", { name: "Preview Morning tech brief" }).click();
        await expect(page.getByText("Preview brief: three headlines.")).toBeVisible();

        // Pause updates row status.
        await page.getByRole("button", { name: "Pause Morning tech brief" }).click();
        await expect(page.getByText("Paused “Morning tech brief”.")).toBeVisible();

        // Delete confirms first, then removes.
        await page.getByRole("button", { name: "Delete Morning tech brief" }).click();
        const dialog = page.getByRole("alertdialog");
        await expect(dialog).toContainText("A copy is saved to the deletion archive.");
        await dialog.getByRole("button", { name: "Delete job" }).click();
        await expect(page.getByText("Deleted job “Morning tech brief”.")).toBeVisible();

        expect(posted.map((item) => item.path)).toEqual(["preview", "pause", "delete"]);

        // Deep link to a missing job shows GoneNote.
        await page.route("**/api/work/jobs?id=*", async (route) => {
          await route.fulfill({ json: { ...enabledData, linked: null } });
        });
        await page.goto("/app/work/jobs?id=j0000000000000ff");
        await expect(page.getByText("That scheduled job is gone. It may have been deleted.")).toBeVisible();
        expect(problems).toEqual([]);
      });

      test(`settings: scheduled jobs switch and No limit options save (${device} ${scheme})`, async ({ page }) => {
        const problems = await watch(page);
        const perms = await (await page.request.get("/api/permissions")).json();
        let savedPayload: unknown = null;
        await page.route("**/api/permissions/jobs", async (route) => {
          savedPayload = route.request().postDataJSON();
          await route.fulfill({
            json: {
              ...perms,
              jobs_limits: { ...perms.jobs_limits, day_usd: "unlimited", run_usd: 0.1, active_limit: 10 },
            },
          });
        });

        await page.goto("/app/system?section=permissions");
        const region = page.getByRole("region", { name: "Job limits" });
        await expect(region).toContainText("No limit removes only the job limit; Dom's overall spend cap still applies.");
        await expect(page.getByRole("switch", { name: "Scheduled jobs" })).toHaveAttribute("aria-checked", "false");
        await expect(region.getByRole("textbox", { name: "Daily budget" })).toHaveValue("0.30");
        await expect(region.getByRole("textbox", { name: "Per-run budget" })).toHaveValue("0.10");
        await expect(region.getByRole("textbox", { name: "Active jobs" })).toHaveValue("10");

        await region.getByRole("switch", { name: "No limit for daily job budget" }).click();
        await expect(region.getByRole("textbox", { name: "Daily budget" })).toBeDisabled();
        await region.getByRole("button", { name: "Save limits" }).click();
        await expect(page.getByText("Scheduled job limits saved.")).toBeVisible();
        expect(savedPayload).toMatchObject({ day_usd: "unlimited", run_usd: 0.1, active_limit: 10 });
        expect(problems).toEqual([]);
      });
    });
  }
}
