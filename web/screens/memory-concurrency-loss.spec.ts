import { expect, test, type Page } from "@playwright/test";
import { LAYERED_PORT, PREVIEW_PORT } from "./preview";

const BASE = `http://127.0.0.1:${PREVIEW_PORT}`;
const LAYERED = `http://127.0.0.1:${LAYERED_PORT}`;

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

// Mark held responses after the app has read them and had a render turn to apply them.
test.beforeEach(async ({ page, context }) => {
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url());
    return url.origin === BASE || url.origin === LAYERED ? route.continue() : route.abort();
  });
  await page.addInitScript(() => {
    const fetchResponse = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const response = await fetchResponse(...args);
      const label = response.headers.get("x-test-response");
      if (!label) return response;
      const mark = () => requestAnimationFrame(() => {
        document.documentElement.setAttribute(`data-handled-${label}`, "true");
      });
      if (response.ok) {
        const json = response.json.bind(response);
        response.json = async () => {
          const value = await json();
          mark();
          return value;
        };
      } else {
        mark();
      }
      return response;
    };
  });
});

async function expectHandled(page: Page, label: string) {
  await expect(page.locator("html")).toHaveAttribute(`data-handled-${label}`, "true");
}

async function emptyReview(page: Page) {
  const response = await page.request.get("/api/memory");
  expect(response.ok()).toBe(true);
  const index = await response.json();
  await page.route("**/api/memory", (route) => route.fulfill({
    json: {
      ...index, imports: [], edits: [], reminders: [], organizing: 0,
      organizing_full: [], organizing_stuck: 0, organizing_disputed: [],
    },
  }));
}

function decodeBase64(data: string): string {
  return Buffer.from(data, "base64").toString("utf8");
}

function makeFact(id: number, pageId: number, pageLabel: string, text: string) {
  return {
    id,
    text,
    layer: "warm" as const,
    status: "current" as const,
    voice: "said" as const,
    kind: "preference",
    page_id: pageId,
    page_label: pageLabel,
    page_kind: "person",
    audience: "owner_dm",
    audience_label: "Only your DM",
    confirmed: true,
    policy: "auto" as const,
    valid_until: null,
    said_by: null,
    source_kind: "owner",
    created_at: "2026-11-22T10:00:00+00:00",
    last_used_at: null,
  };
}

function makePageView(id: number, label: string, facts: ReturnType<typeof makeFact>[]) {
  return {
    page: {
      id,
      kind: "person",
      label,
      default_visibility: "owner_dm",
      defaults: [
        { value: "owner_dm", label: "Only your DM" },
        { value: "any", label: "Any chat" },
      ],
      merge: { pages: [], suggested: [] },
    },
    layers: { hot: [], warm: facts, cold: [] },
    past: [],
    replaced: [],
    linked: [],
  };
}

function makeFactDetail(fact: ReturnType<typeof makeFact>, version = "v1") {
  return {
    version,
    fact,
    sources: [],
    history: [],
    audiences: [{ value: "owner_dm", label: "Only your DM", wider: false }],
    pages: [{ id: fact.page_id, label: fact.page_label }],
    forget: { history: 1, pages: [fact.page_label], messages: 0 },
  };
}

test.describe("non-layered memory UI regressions (B079, B098, B099, B100, B102)", () => {
  test.use({ baseURL: BASE, viewport: { width: 1280, height: 900 } });

  test("B079: editing during import preview drops stale preview, keeps draft, and imports exact checked text", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));

    const firstPreviewStarted = deferred();
    const releaseFirstPreview = deferred();
    const previewBodies: string[] = [];
    const importBodies: string[] = [];

    await page.route("**/api/memory/import-preview", async (route) => {
      const payload = route.request().postDataJSON() as { filename: string; data: string };
      const text = decodeBase64(payload.data);
      previewBodies.push(text);
      if (previewBodies.length === 1) {
        firstPreviewStarted.resolve();
        await releaseFirstPreview.promise;
        return route.fulfill({
          headers: { "x-test-response": "old-preview" },
          json: {
            facts: [{ text: "Prefers green tea (old A)" }],
            duplicates: 0,
            rejected: 0,
            too_long: 0,
            ignored: 0,
            over_limit: 0,
          },
        });
      }
      return route.fulfill({
        json: {
          facts: [{ text: "Prefers espresso (new B)" }],
          duplicates: 0,
          rejected: 0,
          too_long: 0,
          ignored: 0,
          over_limit: 0,
        },
      });
    });

    await page.route("**/api/memory/import", async (route) => {
      const payload = route.request().postDataJSON() as { service: string; filename: string; data: string };
      importBodies.push(decodeBase64(payload.data));
      return route.fulfill({
        json: {
          message: "Added 1 fact for review.",
          result: {
            facts: [{ text: "Prefers espresso (new B)" }],
            duplicates: 0,
            rejected: 0,
            too_long: 0,
            ignored: 0,
            over_limit: 0,
          },
          imports: [],
          edits: [],
          reminders: [],
          organizing: 0,
          organizing_full: [],
          organizing_stuck: 0,
          organizing_disputed: [],
        },
      });
    });

    await page.goto("/app/memory?files=1");
    await page.getByRole("button", { name: "Import memories" }).click();

    const textarea = page.locator("#import-answer");
    await textarea.fill("- Prefers green tea (old A)");
    await page.getByRole("button", { name: "Check what changes" }).click();
    await firstPreviewStarted.promise;

    // Edit while first preview is still in flight.
    await textarea.fill("- Prefers espresso (new B)");
    releaseFirstPreview.resolve();
    await expectHandled(page, "old-preview");

    // Draft stays intact, stale preview A is dropped, and step 3 does not render stale facts.
    await expect(textarea).toHaveValue("- Prefers espresso (new B)");
    await expect(page.getByText("Prefers green tea (old A)")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Add \d+ fact/ })).toHaveCount(0);

    // Re-checking previews B and imports the exact checked B payload.
    await page.getByRole("button", { name: "Check what changes" }).click();
    await expect(page.getByText("Prefers espresso (new B)")).toBeVisible();
    await page.getByRole("button", { name: "Add 1 fact for review" }).click();
    await expect(page.getByText("1 fact waits for your review")).toBeVisible();

    expect(previewBodies).toEqual(["- Prefers green tea (old A)", "- Prefers espresso (new B)"]);
    expect(importBodies).toEqual(["- Prefers espresso (new B)"]);
  });

  for (const outcome of ["success", "error"] as const) {
    test(`B098: a late file read ${outcome} leaves the active file and its draft intact`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));

      const earlyRead = deferred();
      const releaseEarlyRead = deferred();
      const note = (file: string, label: string, content: string) => ({
        file, label, content, version: "v1", readonly: false, limit: 8000, entities: {},
      });

      await page.route("**/api/memory/file?*", async (route) => {
        const file = new URL(route.request().url()).searchParams.get("file");
        if (file === "SOUL.md") {
          earlyRead.resolve();
          await releaseEarlyRead.promise;
          const headers = { "x-test-response": "old-file" };
          return route.fulfill(outcome === "error"
            ? { headers, status: 500 }
            : { headers, json: note(file, "Soul", "Old soul content") });
        }
        if (file === "private/USER.md") {
          return route.fulfill({ json: note(file, "About you", "Initial user content") });
        }
        return route.continue();
      });

      await page.goto("/app/memory");
      const files = page.getByRole("navigation", { name: "Memory files" });
      const userFile = files.getByRole("button", { name: "USER.md", exact: true });
      await expect(page.getByText("memory/MEMORY.md")).toBeVisible();
      await files.getByRole("button", { name: "SOUL.md", exact: true }).click();
      await earlyRead.promise;
      await userFile.click();
      await page.getByRole("tab", { name: "Edit" }).click();
      const editor = page.locator("#memory-text");
      await expect(editor).toHaveValue("Initial user content");
      await editor.fill("Unsaved draft");

      releaseEarlyRead.resolve();
      await expectHandled(page, "old-file");
      await expect(userFile).toHaveAttribute("aria-current", "page");
      await expect(page.getByText("private/USER.md", { exact: true })).toBeVisible();
      await expect(editor).toHaveValue("Unsaved draft");
    });
  }

  for (const selection of ["USER.md", "Core memories"]) {
    test(`L6: returning from Talk shows ${selection} when its read finishes`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));
      const readStarted = deferred();
      const releaseRead = deferred();
      const core = selection === "Core memories";
      const file = "private/USER.md";
      const content = "The selected file finished loading";
      const loading = core ? "Loading core memories…" : "Loading the file…";

      await page.route(core ? "**/api/memory/core" : "**/api/memory/file?*", async (route) => {
        if (!core && new URL(route.request().url()).searchParams.get("file") !== file) {
          return route.continue();
        }
        readStarted.resolve();
        await releaseRead.promise;
        return route.fulfill({
          headers: { "x-test-response": "read-during-talk" },
          json: core ? { cap: 20, items: [] } : {
            file, label: "About you", content, version: "v1", readonly: false, limit: 8000, entities: {},
          },
        });
      });

      await page.goto("/app/memory");
      await expect(page.getByText("memory/MEMORY.md")).toBeVisible();
      const files = page.getByRole("navigation", { name: "Memory files" });
      const selected = files.getByRole("button", { name: selection, exact: true });
      await selected.click();
      await readStarted.promise;
      const skeleton = page.getByRole("status").filter({ hasText: loading });
      await expect(skeleton).toBeAttached();
      const talk = "Talk to Dom about his soul and world";
      await page.getByRole("button", { name: talk, exact: true }).click();
      const conversation = page.getByRole("region", { name: talk });
      await expect(conversation).toBeVisible();

      releaseRead.resolve();
      await expectHandled(page, "read-during-talk");
      await conversation.getByRole("button", { name: "Files", exact: true }).click();

      await expect(selected).toHaveAttribute("aria-current", "page");
      await expect(skeleton).toHaveCount(0);
      const loaded = core
        ? page.getByText("No core memories yet")
        : page.getByRole("tabpanel", { name: "Preview" }).getByText(content);
      await expect(loaded).toBeVisible();
    });
  }

  for (const action of ["Unpin, keep the line", "Delete the line"]) {
    test(`B099: ${action} shows a read failure without sending a save`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));

      const file = "private/USER.md";
      const text = "Allergic to shellfish";
      await page.route("**/api/memory/core", (route) => route.fulfill({
        json: {
          cap: 20,
          items: [{
            file, text: `- ${text}`, raw: `- ${text} {core owner 2026-11-20}`,
            source: "any", by: "owner", day: "2026-11-20", why: "Safety",
          }],
        },
      }));
      await page.route("**/api/memory/file?*", (route) => {
        const requestedFile = new URL(route.request().url()).searchParams.get("file");
        return requestedFile === file ? route.fulfill({ status: 500 }) : route.continue();
      });
      let saveCalls = 0;
      await page.route("**/api/memory/save", (route) => {
        saveCalls++;
        return route.fulfill({ status: 500 });
      });

      await page.goto("/app/memory");
      await page.getByRole("button", { name: "Core memories" }).click();
      await page.getByRole("button", { name: `Delete core memory: ${text}` }).click();
      await page.getByRole("button", { name: action }).click();

      await expect(page.getByText(/Couldn't read .*500/i)).toBeVisible();
      expect(saveCalls).toBe(0);
      await expect(page.getByRole("list", { name: "Core memories" }).getByText(text)).toBeVisible();
    });
  }

  test("B100: New Look non-layered Review tab shows Nothing waits for you when queue is empty", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));

    await emptyReview(page);

    await page.goto("/app/memory/review");
    await expect(page.getByText("Nothing waits for you", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Memory health" })).toBeVisible();
  });

  for (const change of ["background read", "place write", "conflict reload"] as const) {
    test(`B102: a ${change} keeps the version the sheet draft started from`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));

      const sheetFile = "memory/WORLD.md";
      let sheet = { content: "Initial v1 life sheet", version: "v1" };
      let places: { slug: string; name: string; note: string; photo: boolean }[] = [];
      const world = () => ({
        interval_days: 7, max_photo_mb: 5,
        last_change: sheet.version === "v2" ? { day: "2026-11-22", reason: "Newer sheet arrived" } : null,
        sheet: { file: sheetFile, label: "World", readonly: false, limit: 4000, entities: {}, ...sheet },
        places,
      });
      const backgroundStarted = deferred();
      const releaseBackground = deferred();
      let worldReads = 0;
      await page.route("**/api/world", async (route) => {
        if (++worldReads === 2 && change === "background read") {
          backgroundStarted.resolve();
          await releaseBackground.promise;
        }
        await route.fulfill({ json: world() });
      });
      await page.route("**/api/world/place", (route) => {
        sheet = { content: "Dom's newer sheet", version: "v2" };
        places = [{ slug: "gym", name: "Blue gym", note: "Open late", photo: false }];
        return route.fulfill({ json: world() });
      });
      await page.route("**/api/memory/save", (route) => {
        const payload = route.request().postDataJSON();
        if (payload.version !== sheet.version) {
          return route.fulfill({
            status: 409, json: { detail: "This file changed since you opened it." },
          });
        }
        sheet = { content: payload.content, version: "v3" };
        return route.fulfill({ json: { ...sheet, message: "Saved.", entities: {} } });
      });

      await page.goto("/app/memory/world");
      await expect(page.getByText(sheet.content)).toBeVisible();
      if (change === "background read") {
        await page.locator('main a[href="/app/memory"]').click();
        await expect(page).toHaveURL(/\/app\/memory$/);
        sheet = { content: "Dom's newer sheet", version: "v2" };
        await page.locator('main a[href="/app/memory/world"]').click();
        await backgroundStarted.promise;
      }

      await page.getByRole("button", { name: "Edit sheet" }).click();
      const editor = page.locator("#world-sheet");
      await expect(editor).toHaveValue("Initial v1 life sheet");
      await editor.fill("My draft from v1");
      const save = page.getByRole("button", { name: "Save sheet" });
      const saveRequest = async () => {
        const [request] = await Promise.all([
          page.waitForRequest("**/api/memory/save"),
          save.click(),
        ]);
        return request.postDataJSON();
      };

      if (change === "background read") {
        releaseBackground.resolve();
        await expect(page.getByText(/Newer sheet arrived/)).toBeVisible();
      } else if (change === "place write") {
        await page.locator("#new-place-name").fill("Blue gym");
        await page.locator("#new-place-note").fill("Open late");
        await page.getByRole("button", { name: "Add place" }).click();
        await expect(page.getByText("Blue gym", { exact: true })).toBeVisible();
      } else {
        sheet = { content: "Dom's newer sheet", version: "v2" };
        expect(await saveRequest()).toEqual({ file: sheetFile, version: "v1", content: "My draft from v1" });
        await expect(page.getByText(/Newer sheet arrived/)).toBeVisible();
      }

      expect(await saveRequest()).toEqual({ file: sheetFile, version: "v1", content: "My draft from v1" });
      await expect(save).toBeEnabled();
      await expect(editor).toHaveValue("My draft from v1");
      expect(sheet).toEqual({ version: "v2", content: "Dom's newer sheet" });

      if (change === "conflict reload") {
        await page.getByRole("button", { name: "Discard my edit and reload" }).click();
        await expect(editor).toHaveValue("Dom's newer sheet");
        await editor.fill("Merged v2 with my edit");
        expect(await saveRequest()).toEqual({ file: sheetFile, version: "v2", content: "Merged v2 with my edit" });
        await expect(page.getByText("Merged v2 with my edit")).toBeVisible();
      }
    });
  }
});

test.describe("layered memory UI regressions (B095, B096, B097, B100 inbox guard)", () => {
  test.use({ baseURL: LAYERED, viewport: { width: 1280, height: 900 } });

  test("B095: Classic layered memory drops late response for earlier page instead of falling back to skeleton", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));

    const page101Started = deferred();
    const releasePage101 = deferred();

    await page.route("**/api/memory/layered", async (route) => {
      return route.fulfill({
        json: {
          budget: 1000,
          target: 800,
          used: 120,
          always_in_mind: [],
          inbox: 0,
          recent: [],
          pages: [
            { id: 101, kind: "person", label: "Alpha", default_visibility: "owner_dm", facts: 1, always_in_mind: 0 },
            { id: 102, kind: "person", label: "Beta", default_visibility: "owner_dm", facts: 1, always_in_mind: 0 },
          ],
        },
      });
    });

    await page.route("**/api/memory/layered/page?*", async (route) => {
      const id = Number(new URL(route.request().url()).searchParams.get("id"));
      if (id === 101) {
        page101Started.resolve();
        await releasePage101.promise;
        return route.fulfill({
          headers: { "x-test-response": "old-page" },
          json: makePageView(101, "Alpha", [makeFact(1, 101, "Alpha", "Alpha fact")]),
        });
      }
      return route.fulfill({ json: makePageView(102, "Beta", [makeFact(2, 102, "Beta", "Beta fact")]) });
    });

    await page.goto("/app/memory");
    await page.getByRole("link", { name: /^Alpha/ }).click();
    await page101Started.promise;

    // Quickly go back and open Beta before Alpha resolves.
    await page.goBack();
    await page.getByRole("link", { name: /^Beta/ }).click();
    await expect(page.getByRole("heading", { name: "Beta", level: 2 })).toBeVisible();
    await expect(page.getByText("Beta fact")).toBeVisible();

    // Release Alpha's late answer: Beta must stay shown with no skeleton.
    releasePage101.resolve();
    await expectHandled(page, "old-page");
    await expect(page.getByRole("heading", { name: "Beta", level: 2 })).toBeVisible();
    await expect(page.getByText("Beta fact")).toBeVisible();
    await expect(page.locator("main [aria-busy=true]")).toHaveCount(0);
  });

  test("B096: New Look ?fact= link opens its drawer only once and never reopens or hijacks on page reload", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));

    let fact5Exists = true;
    let fact7Text = "Other fact seven";
    let visibility = "owner_dm";
    let pageLoads = 0;

    const currentFacts = () => [
      ...(fact5Exists ? [makeFact(5, 101, "Alex", "Linked fact five")] : []),
      makeFact(7, 101, "Alex", fact7Text),
    ];

    await page.route("**/api/memory/layered/page?id=101", async (route) => {
      pageLoads++;
      const data = makePageView(101, visibility === "any" ? "Alex (updated)" : "Alex", currentFacts());
      data.page.default_visibility = visibility;
      return route.fulfill({ headers: { "x-test-response": `fact-page-${pageLoads}` }, json: data });
    });

    await page.route("**/api/memory/layered/fact?id=5", async (route) => {
      if (!fact5Exists) return route.fulfill({ status: 404, json: { detail: "Fact not found." } });
      return route.fulfill({ json: makeFactDetail(makeFact(5, 101, "Alex", "Linked fact five"), "v5") });
    });

    await page.route("**/api/memory/layered/fact?id=7", async (route) => {
      return route.fulfill({ json: makeFactDetail(makeFact(7, 101, "Alex", fact7Text), "v7") });
    });

    await page.route("**/api/memory/layered/page", async (route) => {
      visibility = route.request().postDataJSON().default_visibility;
      return route.fulfill({ json: { unit: 1 } });
    });

    await page.route("**/api/memory/layered/fact", async (route) => {
      const payload = route.request().postDataJSON() as { id: number; action: string; value?: string };
      if (payload.id === 7 && payload.action === "correct" && payload.value) fact7Text = payload.value;
      return route.fulfill({ json: { unit: 2 } });
    });

    await page.route("**/api/memory/layered/forget", async (route) => {
      const payload = route.request().postDataJSON() as { id: number };
      if (payload.id === 5) fact5Exists = false;
      return route.fulfill({ json: { unit: 3 } });
    });

    // 1. Coming from a ?fact=5 link opens fact 5 once.
    await page.goto("/app/memory?page=101&fact=5");
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText("Linked fact five")).toBeVisible();

    // 2. Closing the drawer and triggering a page reload must NOT reopen fact 5.
    await page.getByRole("button", { name: "Close the fact" }).click();
    await expect(dialog).toHaveCount(0);
    const loadsBeforeDefault = pageLoads;
    await page.locator("#page-default").selectOption("any");
    await expectHandled(page, `fact-page-${loadsBeforeDefault + 1}`);
    await expect(page.getByRole("heading", { name: "Alex (updated)", exact: true })).toBeAttached();
    await expect(dialog).toHaveCount(0);

    // 3. Opening and editing fact 7 triggers onchanged=load; drawer must stay on fact 7, not switch back to 5.
    await page.getByRole("button", { name: /Other fact seven/ }).click();
    await expect(dialog.getByText("Other fact seven")).toBeVisible();
    await page.getByRole("button", { name: "Edit fact" }).click();
    await page.locator("#fact-text").fill("Other fact seven edited");
    const loadsBeforeEdit = pageLoads;
    await page.getByRole("button", { name: "Save wording" }).click();
    await expectHandled(page, `fact-page-${loadsBeforeEdit + 1}`);
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText("Other fact seven edited")).toBeVisible();
    await expect(dialog.getByText("Linked fact five")).toHaveCount(0);

    // 4. Forgetting fact 5 from a fresh ?fact=5 visit closes drawer and must NOT reopen on reload.
    await page.goto("/app/memory?page=101&fact=5");
    await expect(dialog.getByText("Linked fact five")).toBeVisible();
    const loadsBeforeForget = pageLoads;
    await page.getByRole("button", { name: "Forget…" }).click();
    await page.getByRole("button", { name: "Forget", exact: true }).click();
    await expectHandled(page, `fact-page-${loadsBeforeForget + 1}`);
    await expect(dialog).toHaveCount(0);
  });

  test("B097: failed Dom's life reload after journal action keeps World mounted with its unsaved draft and offers Try again", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));

    let domGets = 0;
    let removed = false;

    await page.route("**/api/memory/layered/dom", async (route) => {
      if (route.request().method() === "POST") {
        removed = true;
        return route.fulfill({ json: { message: "Removed." } });
      }
      domGets++;
      if (domGets === 2) {
        return route.fulfill({ status: 500, body: "temporary failure" });
      }
      return route.fulfill({
        json: {
          journal: [{ date: "2026-11-22", mood: "calm", entry: "Quiet Sunday walk." }],
          interests: ["## Outdoors", "- Tide pools"],
          reflections: removed
            ? []
            : [{ id: 42, page_label: "Alex", journal_date: "2026-11-21", text: "Glad we caught up." }],
        },
      });
    });

    await page.goto("/app/memory/dom");
    await expect(page.getByText("Glad we caught up.")).toBeVisible();

    // Open World and create unsaved drafts for both life sheet and place.
    await page.getByRole("button", { name: "Life sheet and places" }).click();
    await page.getByRole("button", { name: "Edit sheet" }).click();
    await page.locator("#world-sheet").fill("Unsaved world sheet draft");
    await page.getByRole("button", { name: "Add place" }).click();
    await page.locator("#new-place-name").fill("Harbor cafe");

    // Return to journal and trigger a journal action whose post-action reload fails with 500.
    await page.getByRole("button", { name: "Back to journal" }).click();
    await page.getByRole("button", { name: "Remove this feeling" }).click();

    // Inline error note with Try again appears, while Dom's life view stays mounted.
    const alert = page.getByRole("alert").filter({ hasText: "Couldn't refresh Dom's memory" });
    await expect(alert).toBeVisible();
    await expect(alert.getByRole("button", { name: "Try again" })).toBeVisible();
    await expect(page.getByText("Quiet Sunday walk.")).toBeVisible();

    // World editor was never unmounted: both unsaved drafts are still intact!
    await page.getByRole("button", { name: "Life sheet and places" }).click();
    await expect(page.locator("#world-sheet")).toHaveValue("Unsaved world sheet draft");
    await expect(page.locator("#new-place-name")).toHaveValue("Harbor cafe");

    // Clicking Try again succeeds, clears the inline error, and still keeps the World drafts.
    await alert.getByRole("button", { name: "Try again" }).click();
    await expect(alert).toHaveCount(0);
    await expect(page.locator("#world-sheet")).toHaveValue("Unsaved world sheet draft");
    await expect(page.locator("#new-place-name")).toHaveValue("Harbor cafe");
  });

  test("B100 guard: layered Inbox keeps its single Nothing waiting note without duplicating Nothing waits for you", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));

    await page.route("**/api/memory/layered/inbox", async (route) => {
      return route.fulfill({ json: { items: [], pages: [] } });
    });
    await emptyReview(page);

    await page.goto("/app/memory/inbox");
    await expect(page.getByText("Nothing waiting", { exact: true })).toBeVisible();
    await expect(page.getByText("Nothing waits for you", { exact: true })).toHaveCount(0);
  });
});
