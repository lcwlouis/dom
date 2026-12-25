import { expect, test, type Page, type Route } from "@playwright/test";
import type {
  ModelSettings,
  PendingSend,
  WaitingCard,
  Reminder,
  ScheduledJob,
  Service,
  ServicesView,
  SpendView,
  SttView,
  WaitingData,
} from "../src/lib/api";

async function setLook(page: Page, look: "classic" | "new") {
  await page.addInitScript((value) => localStorage.setItem("dom-look", value), look);
}

test.describe("audit-0201 web regressions", () => {
  test("B081: emptying desktop host min_free_memory_mb is rejected instead of saving 0", async ({ page }) => {
    await setLook(page, "classic");
    const view: ServicesView = await (await page.request.get("/api/services")).json();
    const host: Service = {
      id: "desktop:local",
      label: "Local host",
      state: "ok",
      detail: "Idle.",
      help: "Local desktop host.",
      can_test: false,
      restart_required: false,
      configured: true,
      connected: null,
      permitted: null,
      working: null,
      pending_restart: null,
      diagnostics: null,
      permissions: [],
      links: [],
      children: [],
      fields: [
        {
          name: "max_containers",
          label: "Most containers at once",
          kind: "int",
          value: 2,
          is_set: true,
          min: 1,
          max: 64,
          editable: true,
          help: "",
        },
        {
          name: "min_free_memory_mb",
          label: "Memory to keep free (MB)",
          kind: "int",
          value: 512,
          is_set: true,
          min: 0,
          max: 1_000_000,
          editable: true,
          help: "",
        },
      ],
    };
    const desktop = view.services.find((s) => s.id === "desktop")!;
    desktop.children = [host];
    const savedBodies: Record<string, unknown>[] = [];
    await page.route("**/api/services", (route) => route.fulfill({ json: view }));
    await page.route("**/api/services/save", async (route) => {
      savedBodies.push(route.request().postDataJSON());
      await route.fulfill({ json: view });
    });

    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Services" }).click();
    const region = page.getByRole("region", { name: "Local host" });
    const memoryInput = region.getByLabel("Memory to keep free (MB)");
    const saveButton = region.getByRole("button", { name: "Save Local host" });

    await memoryInput.fill("");
    await expect(memoryInput).toHaveAttribute("aria-invalid", "true");
    await expect(region.getByRole("alert")).toHaveText("Enter a whole number in the allowed range.");
    await expect(saveButton).toBeDisabled();
    expect(savedBodies).toHaveLength(0);

    // Explicitly typing 0 remains allowed because min is 0.
    await memoryInput.fill("0");
    await expect(memoryInput).not.toHaveAttribute("aria-invalid", "true");
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect.poll(() => savedBodies.length).toBe(1);
    expect(savedBodies[0]).toEqual({
      revision: view.revision,
      id: "desktop:local",
      fields: { min_free_memory_mb: 0 },
    });
  });

  test("B082: cancelling STT edit clears test result and ignores in-flight test responses", async ({ page }) => {
    await setLook(page, "classic");
    const stt: SttView = {
      revision: "stt-rev-1",
      base_url: "http://127.0.0.1:8000/v1",
      model: "whisper-1",
      language: "",
      api_key_env: "",
      key_set: false,
    };
    // Signal from the browser after the delayed JSON and its promise continuations have run.
    await page.addInitScript(() => {
      const json = Response.prototype.json;
      Response.prototype.json = async function () {
        const body = await json.call(this);
        if (body?.error === "Late failure") {
          setTimeout(() => document.documentElement.setAttribute("data-late-test-read", ""), 0);
        }
        return body;
      };
    });
    let delayedTest: Route | undefined;
    let testCalls = 0;
    await page.route("**/api/media/stt", (route) => route.fulfill({ json: stt }));
    await page.route("**/api/media/stt/test", async (route) => {
      testCalls += 1;
      if (testCalls === 1) {
        await route.fulfill({ json: { ok: false, latency_ms: 42, reply: "", error: "Bad host" } });
        return;
      }
      delayedTest = route;
    });

    await page.goto("/app/system");
    await page.getByRole("tab", { name: "Providers" }).click();
    const card = page.getByRole("region", { name: "Speech-to-text" });
    await expect(card).toBeVisible();

    // Case 1: completed failure cleared on cancel.
    await card.getByRole("button", { name: /Edit/ }).click();
    await page.locator("#stt-provider-url").fill("http://127.0.0.1:9999/v1");
    await page.getByRole("button", { name: "Test these settings" }).click();
    await expect(page.getByText(/Bad host/)).toBeVisible();
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(card.getByText(/Bad host/)).toHaveCount(0);

    // Case 2: in-flight test ignored after cancel.
    await card.getByRole("button", { name: /Edit/ }).click();
    await page.locator("#stt-provider-url").fill("http://127.0.0.1:9998/v1");
    await page.getByRole("button", { name: "Test these settings" }).click();
    await expect.poll(() => testCalls).toBe(2);
    await page.getByRole("button", { name: "Cancel" }).click();
    await delayedTest!.fulfill({ json: { ok: false, latency_ms: 99, reply: "", error: "Late failure" } });
    await expect(page.locator("html")).toHaveAttribute("data-late-test-read", "");
    await expect(card.getByText(/Late failure/)).toHaveCount(0);
    await expect(card.getByText(/Testing…/)).toHaveCount(0);
  });

  test("B083: StudioBackupEditor keeps custom key input visible when typing passes through a provider key", async ({ page }) => {
    await setLook(page, "classic");
    const models: ModelSettings = await (await page.request.get("/api/models")).json();
    const mediaProvider = models.providers.find((p) => p.type === "media" && p.kind === "openrouter" && p.api_key_env);
    const providerKey = mediaProvider?.api_key_env ?? "OPENROUTER_MEDIA_API_KEY";
    if (!mediaProvider) {
      models.providers.push({
        name: "openrouter-media",
        kind: "openrouter",
        type: "media",
        base_url: "https://openrouter.ai/api/v1",
        api_key_env: providerKey,
        key_set: true,
        is_local: false,
        saved: true,
        listable: false,
        capabilities: { effort: "unsupported", efforts: [], default_effort: null, listing: false },
        uses: [],
      });
    }
    models.studio.image = [
      {
        provider: "openrouter_image",
        model: "example/image",
        api_key_env: "CUSTOM_IMAGE_KEY",
        paid: false,
        voice: null,
        supports_reference: true,
        allow_without_reference: false,
        data_policy: "zdr",
        key_set: true,
      },
    ];
    await page.route("**/api/models", (route) => route.fulfill({ json: models }));

    await page.goto("/app/system");
    const imageCard = page.locator('[aria-labelledby="studio-image-title"]');
    await imageCard.getByRole("button", { name: /^Edit .*backup 1$/ }).click();
    const keyInput = page.locator("#studio-image-editor-key");
    await expect(keyInput).toBeVisible();
    await expect(keyInput).toHaveValue("CUSTOM_IMAGE_KEY");

    await keyInput.click();
    await keyInput.fill(providerKey);
    await expect(keyInput).toBeVisible();
    await expect(keyInput).toBeFocused();
    await keyInput.pressSequentially("_2");
    await expect(keyInput).toHaveValue(`${providerKey}_2`);
    await expect(keyInput).toBeVisible();
  });

  test("B085: classic PendingSend keeps polling every few seconds while listed at zero", async ({ page }) => {
    await setLook(page, "classic");
    const now = new Date("2026-11-22T20:30:00Z");
    await page.clock.install({ time: now });
    await page.clock.pauseAt(new Date(now.getTime() + 1_000));
    let reads = 0;
    const pendingSend: PendingSend = {
      id: 42,
      proposal_id: "p000000000000042",
      title: "Weekend crew",
      text: "On my way",
      reason: "Scheduled auto-send",
      kind: "message",
      seconds_left: 2,
    };
    const payload: WaitingData = {
      decisions: 0,
      automatic_sends: 0,
      as_of: "2026-11-22T20:30:00Z",
      count: 0,
      kind: "",
      source: "",
      kinds: [],
      notices: { network: "", storage: "" },
      cards: [],
      sending: [pendingSend],
      settled: [],
      chats: [],
      desktop_permissions: [],
      secret_requests: [],
      approve_all_kinds: [],
      sources: [],
      sleep_hours: { start: "23:00", end: "07:00" },
    };

    await page.route("**/api/waiting*", (route) => {
      reads += 1;
      const sending = reads === 1 ? [pendingSend] : reads === 2 ? [{ ...pendingSend, seconds_left: 0 }] : [];
      return route.fulfill({ json: { ...payload, sending } });
    });

    await page.goto("/app/waiting");
    const card = page.getByRole("listitem").filter({ hasText: "To Weekend crew" });
    await expect(card.getByRole("timer")).toContainText(/Goes out by itself in [1-2] s/);

    // Reach zero and let initial 1.5s poll fire.
    const beforeZero = reads;
    await page.clock.runFor(2_000);
    await expect(card.getByRole("timer")).toContainText("Sending now…");
    await page.clock.runFor(2_000);
    await expect.poll(() => reads).toBeGreaterThan(beforeZero);
    const afterFirstPoll = reads;

    // Still listed at zero: keeps polling again after ~3s.
    await page.clock.runFor(4_000);
    await expect.poll(() => reads).toBeGreaterThan(afterFirstPoll);
    await expect(card).toHaveCount(0);
  });

  test("B086: new-look Make it a job opens the job card directly in edit mode", async ({ page }) => {
    await setLook(page, "new");
    const reminder: WaitingCard = {
      id: "p000000000000101",
      type: "proposal",
      kind: "reminder",
      label: "Reminder",
      title: "Check weather",
      text: "Check the weather every morning",
      revision: "r1",
      can_approve: true,
      can_make_job: true,
      held: "Could not understand the schedule.",
    };
    const jobCard: WaitingCard = {
      id: "p000000000000202",
      type: "proposal",
      kind: "job",
      label: "Scheduled job",
      title: "Morning weather",
      text: "Check the weather every morning",
      instruction: "Check the weather every morning",
      queries: [],
      days: 31,
      at: "08:00",
      revision: "j1",
      can_approve: true,
    };
    const base: WaitingData = {
      decisions: 0,
      automatic_sends: 0,
      as_of: "2026-11-22T20:30:00Z",
      count: 0,
      kind: "",
      source: "",
      kinds: [],
      notices: { network: "", storage: "" },
      cards: [reminder],
      sending: [],
      settled: [],
      chats: [],
      desktop_permissions: [],
      secret_requests: [],
      approve_all_kinds: [],
      sources: [],
      sleep_hours: { start: "23:00", end: "07:00" },
    };

    await page.route("**/api/waiting*", (route) => route.fulfill({ json: base }));
    await page.route("**/api/waiting/reminder/to-job", (route) =>
      route.fulfill({
        json: {
          ...base,
          ok: true,
          message: "Created job draft.",
          job_id: jobCard.id,
          cards: [jobCard],
        },
      }),
    );

    await page.goto("/app/waiting");
    await page.locator("#waiting-proposal-p000000000000101").click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: "Make it a job" }).click();
    await expect(dialog.getByLabel("Title")).toHaveValue("Morning weather");
    await expect(dialog.getByRole("button", { name: "Save changes" })).toBeVisible();
  });

  test("B087: classic job edit conflict keeps draft and original revision until Load latest", async ({ page }) => {
    await setLook(page, "classic");
    const data = await (await page.request.get("/api/work/jobs")).json();
    const job: ScheduledJob = data.jobs[0];
    const first = job.updated_at;
    data.enabled = true;
    const revisions: string[] = [];

    await page.route("**/api/work/jobs*", (route) => route.fulfill({ json: data }));
    await page.route("**/api/work/jobs/update", (route) => {
      const { expected, title } = route.request().postDataJSON();
      revisions.push(expected);
      if (expected !== job.updated_at) {
        return route.fulfill({ status: 409, json: { detail: "Another edit arrived." } });
      }
      return route.fulfill({ json: { ...data, ok: true, message: "Job updated.", jobs: [{ ...job, title }] } });
    });

    await page.goto("/app/work/jobs");
    await page.getByRole("button", { name: `Edit ${job.title}` }).click();
    const title = page.getByLabel("Title", { exact: true });
    await title.fill("My classic draft");

    // Simulate a concurrent edit elsewhere.
    Object.assign(job, { title: "Remote update", updated_at: "second" });

    const save = page.getByRole("button", { name: "Save changes" });
    await save.click();
    await expect(page.getByRole("alert").filter({ hasText: "Another edit arrived." })).toBeVisible();
    await expect(title).toHaveValue("My classic draft");

    // Repeated Save keeps the original revision rather than silently overwriting the remote update.
    await save.click();
    await expect.poll(() => revisions.length).toBe(2);
    expect(revisions).toEqual([first, first]);

    // Load latest explicitly reloads the fresh revision.
    await page.getByRole("button", { name: "Load latest" }).click();
    await expect(title).toHaveValue("Remote update");
    await title.fill("Revised after review");
    await save.click();
    await expect(page.getByRole("button", { name: "Edit Revised after review" })).toBeVisible();
    expect(revisions).toEqual([first, first, "second"]);
  });

  test("E004: classic single-reminder cancel sends expected created_at", async ({ page }) => {
    await setLook(page, "classic");
    const reminder: Reminder = {
      id: "r01",
      text: "Water the fern",
      due: "2026-12-01 09:00",
      importance: "normal",
      repeat: "",
      status: "active",
      undeliverable: false,
      created_at: "2026-11-20T09:01:00+00:00",
      needs_time: false,
    };
    const cancels: Record<string, unknown>[] = [];
    await page.route("**/api/work/reminders", (route) =>
      route.fulfill({ json: { ok: true, message: "", linked: null, reminders: [reminder] } }),
    );
    await page.route("**/api/work/reminders/cancel", (route) => {
      cancels.push(route.request().postDataJSON());
      return route.fulfill({
        json: { ok: true, message: "Cancelled.", linked: null, reminders: [{ ...reminder, status: "cancelled" }] },
      });
    });

    await page.goto("/app/work/reminders");
    await page.getByRole("button", { name: "Actions for reminder Water the fern" }).click();
    await page.getByRole("menuitem", { name: "Cancel reminder" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Cancel reminder" }).click();
    await expect.poll(() => cancels.length).toBe(1);
    expect(cancels[0]).toEqual({ id: "r01", expected: "2026-11-20T09:01:00+00:00" });
  });

  test("E007: classic Spend handles 409 conflicts and offers Reload limits", async ({ page }) => {
    await setLook(page, "classic");
    let loaded: SpendView = await (await page.request.get("/api/spend")).json();
    let reads = 0;
    await page.route("**/api/spend", (route) => {
      reads += 1;
      return route.fulfill({ json: loaded });
    });
    await page.route("**/api/spend/caps", (route) =>
      route.fulfill({ status: 409, json: { detail: "Limits changed elsewhere." } }),
    );

    await page.goto("/app/system/spend");
    const daily = page.locator("#cap-daily");
    const save = page.getByRole("button", { name: "Save caps" });
    await daily.fill("7");
    await save.click();

    await expect(page.getByRole("alert").filter({ hasText: /Review the latest limits/ })).toBeVisible();
    await expect(save).toBeDisabled();
    await expect(daily).toHaveValue("7");

    // Reloading replaces the draft with fresh limits and clears conflict.
    loaded = { ...loaded, revision: "rev-fresh", today: { ...loaded.today, cap: 12 } };
    const readsBefore = reads;
    await page.getByRole("button", { name: "Reload limits" }).click();
    await expect.poll(() => reads).toBeGreaterThan(readsBefore);
    await expect(daily).toHaveValue("12");
    await expect(page.getByText(/Review the latest limits/)).toHaveCount(0);
  });

  test("E008: JobForm validates all three Unicode code point limits", async ({ page }) => {
    await setLook(page, "classic");
    const data = await (await page.request.get("/api/work/jobs")).json();
    data.enabled = true;
    data.setup = { ...data.setup, jev: true, search: true };
    data.jobs = [];
    await page.route("**/api/work/jobs*", (route) => route.fulfill({ json: data }));

    await page.goto("/app/work/jobs");
    await page.getByRole("button", { name: "New job" }).click();
    const title = page.getByLabel("Title", { exact: true });
    const instruction = page.getByLabel("Instruction", { exact: true });
    const create = page.getByRole("button", { name: "Create job" });

    const sixtyEmojis = "😀".repeat(60); // 60 code points, 120 UTF-16 code units
    await title.fill(sixtyEmojis);
    await instruction.fill("😀".repeat(1000));
    await page.getByRole("button", { name: "Add search query" }).click();
    const query = page.getByRole("textbox", { name: "Search query 1" });
    await query.fill("😀".repeat(120));
    await expect(page.getByText("60/60")).toBeVisible();
    await expect(create).toBeEnabled();

    await title.fill("😀".repeat(61));
    await expect(page.getByText("61/60")).toBeVisible();
    await expect(page.getByRole("alert").filter({ hasText: "Title must be 60 characters or fewer." })).toBeVisible();
    await expect(create).toBeDisabled();

    await title.fill(sixtyEmojis);
    await instruction.fill("😀".repeat(1001));
    await expect(page.getByRole("alert").filter({ hasText: "Instruction must be 1,000 characters or fewer." })).toBeVisible();
    await expect(create).toBeDisabled();

    await instruction.fill("😀".repeat(1000));
    await query.fill("😀".repeat(121));
    await expect(page.getByRole("alert").filter({ hasText: "Each search query must be 120 characters or fewer." })).toBeVisible();
    await expect(create).toBeDisabled();

    await query.fill("😀".repeat(120));
    await expect(create).toBeEnabled();
  });

  test("E013: DayBars scales sub-dollar daily spend relative to the peak instead of flooring at 1", async ({ page }) => {
    await setLook(page, "new");
    const data: SpendView = await (await page.request.get("/api/spend")).json();
    data.daily = data.daily.slice(0, 3).map((day, idx) => ({
      ...day,
      date: `2026-12-0${idx + 1}`,
      spent: [0, 0.01, 0.03][idx],
      estimated: false,
      areas: { search: 0, memory: 0, media: 0, chat: 0, desktop: 0 },
    }));
    await page.route("**/api/spend", (route) => route.fulfill({ json: data }));

    await page.goto("/app/system/spend");
    const buttons = page.getByRole("group", { name: "Daily spend" }).getByRole("button");
    await expect(buttons).toHaveCount(3);
    const heights = await buttons.evaluateAll((els) =>
      els.map((el) => {
        const bar = el.querySelector<HTMLElement>("span[style*='height']");
        return bar ? parseFloat(bar.style.height) : -1;
      }),
    );
    expect(heights[0]).toBe(4);
    expect(heights[1]).toBeCloseTo((0.01 / 0.03) * 100, 1);
    expect(heights[2]).toBe(100);
  });
});
