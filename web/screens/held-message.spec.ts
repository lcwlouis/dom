import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import type { WaitingCard, WaitingData } from "../src/lib/api";

type Proposal = Extract<WaitingCard, { type: "proposal" }>;

const PREVIEW_NOW = new Date("2026-11-22T20:30:00Z");
const CHANGED = "This changed since you looked, or this view is out of date. Review the current version.";
const lookOn = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));

const bookClubCard = (text: string, revision: string): Proposal =>
  ({
    type: "proposal",
    id: "p0000000000000a1",
    kind: "cross_chat",
    label: "Message to another chat, drafted after Dom read outside content",
    title: 'Send a message to "Book club"',
    revision,
    text,
    reason: "Alex asked in your DM to let Book club know.",
    leak_score: 0,
  }) as Proposal;

const openerCard = (revision: string): Proposal =>
  ({
    type: "proposal",
    id: "p0000000000000a2",
    kind: "cross_chat",
    label: "Message to another chat",
    title: 'Start a conversation in "Weekend crew"',
    revision,
    text: "Anyone up for a walk by the harbour tomorrow morning?",
    reason: "Dom wants to start a conversation there",
    leak_score: null,
    opener: { leak: "Checked by Jev" },
  }) as Proposal;

const printerCard = (oldIp: string, newIp: string, revision: string): Proposal =>
  ({
    type: "proposal",
    id: "p0000000000000a3",
    kind: "lan_address",
    label: "LAN address change",
    title: "The printer moved",
    revision,
    old: oldIp,
    new: newIp,
    address_name: "printer",
    places: ["config.toml"],
    macs: [],
  }) as Proposal;

const settledRow = (card: Proposal, status: "approved" | "rejected") => ({
  id: card.id,
  label: card.label,
  status,
  outcome: status,
  title: card.title,
  created_at: "2026-11-22T20:31:00+00:00",
});

class FakeCrossChatWaiting {
  cards: Proposal[] = [
    bookClubCard("Book club tonight at 19:30. Bring chapter 7 and the notes from Alex!", "book-r1"),
    openerCard("crew-r1"),
  ];
  sending: WaitingData["sending"] = [];
  settled: WaitingData["settled"] = [];
  posts: { path: string; body: Record<string, unknown> }[] = [];
  effects: string[] = [];
  reads = 0;

  constructor(readonly base: WaitingData) {}

  view(linked: string | null = null, kind = "", source = ""): WaitingData {
    const cards = this.cards.filter((card) => (!kind || card.kind === kind));
    return {
      ...this.base,
      kind,
      source,
      kinds: ["cross_chat", "lan_address"],
      sources: ["dm"],
      source_labels: { dm: "Your DM" },
      chats: [],
      sending: kind && kind !== "cross_chat" ? [] : this.sending,
      desktop_permissions: [],
      secret_requests: [],
      cards,
      settled: this.settled,
      count: cards.length + this.sending.length,
      decisions: cards.length,
      automatic_sends: this.sending.length,
      linked,
    };
  }

  decide(body: { id: string; decision: string; revision?: string }) {
    const card = this.cards.find((item) => item.id === body.id);
    if (!card) {
      return { ok: false, message: "already handled", approval: "handled", delivery: null, current: null, ...this.view() };
    }
    if (card.revision !== body.revision) {
      return { ok: false, message: CHANGED, approval: "changed", delivery: null, current: card, ...this.view() };
    }
    const approved = body.decision === "approve";
    const status = approved ? "approved" : "rejected";
    this.cards = this.cards.filter((item) => item.id !== card.id);
    this.settled = [settledRow(card, status), ...this.settled];
    this.effects.push(`${status}:${card.id}@${card.revision}`);
    return {
      ok: true,
      message: approved ? "Approved" : "Rejected",
      approval: status,
      delivery: approved ? "queued" : null,
      current: null,
      ...this.view(),
    };
  }

  async install(
    page: Page,
    {
      legacyNumber = "42",
      lose = false,
      failReads = false,
      postStatus,
      postOverride,
      delivery = "queued",
      holdRead = false,
    }: {
      legacyNumber?: string;
      lose?: boolean | number;
      failReads?: boolean;
      postStatus?: number;
      postOverride?: (body: { id: string; decision: string; revision?: string }) => object | null;
      delivery?: "queued" | "pending" | "failed";
      holdRead?: boolean;
    } = {},
  ) {
    let heldResolve: (() => void) | null = null;
    const heldState = {
      failReads,
      lose,
      postStatus,
      delivery,
      holdNextRead: holdRead,
      waitForHeldRead: async () => {
        if (heldResolve) {
          heldResolve();
          heldResolve = null;
        }
      },
    };

    await page.route(/\/api\/waiting(\?.*)?$/, async (route) => {
      this.reads++;
      if (heldState.holdNextRead) {
        heldState.holdNextRead = false;
        await new Promise<void>((resolve) => {
          heldResolve = resolve;
        });
      }
      if (heldState.failReads) {
        return route.fulfill({ status: 500, json: { detail: "Server unavailable" } });
      }
      const url = new URL(route.request().url());
      const id = url.searchParams.get("id");
      const kind = url.searchParams.get("kind") ?? "";
      const source = url.searchParams.get("source") ?? "";
      const resolved = id === legacyNumber ? "p0000000000000a1" : null;
      await route.fulfill({ json: this.view(resolved, kind, source) });
    });
    await page.route("**/api/waiting/decide", async (route) => {
      const body = route.request().postDataJSON();
      this.posts.push({ path: "/api/waiting/decide", body });
      if (heldState.postStatus) {
        return route.fulfill({ status: heldState.postStatus, json: { detail: "Validation failed for this item." } });
      }
      const override = postOverride?.(body);
      if (override) {
        return route.fulfill({ json: { ...this.view(), ...override } });
      }
      const answer = this.decide(body);
      if (answer.approval === "approved" && answer.delivery) {
        answer.delivery = heldState.delivery;
      }
      if (heldState.lose === true) return route.abort("connectionreset");
      if (typeof heldState.lose === "number") return route.fulfill({ status: heldState.lose, contentType: "text/html", body: "<h1>Bad gateway</h1>" });
      await route.fulfill({ json: answer });
    });

    return heldState;
  }
}

async function createServer(page: Page): Promise<FakeCrossChatWaiting> {
  const base = await (await page.request.get("/api/waiting")).json();
  return new FakeCrossChatWaiting(base);
}

async function axe(page: Page, scope: string) {
  const result = await new AxeBuilder({ page }).include(scope).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

for (const scheme of ["light", "dark"] as const) {
  test.describe(`held message approval journey in new look (${scheme})`, () => {
    test.use({ viewport: { width: 1280, height: 900 }, colorScheme: scheme });

    test("preview -> Inspect -> Approve -> settled state with keyboard and WCAG AA", async ({ page }) => {
      await lookOn(page);
      const server = await createServer(page);
      await server.install(page);

      await page.goto("/app/waiting");
      await expect(page.locator('[data-look="new"]')).toHaveCount(1);

      const panel = page.getByRole("region", { name: "Messages to other chats" });
      await expect(panel).toBeVisible();
      const rowButton = panel.getByRole("button", { name: /Send a message to "Book club"/ });
      await expect(rowButton).toContainText("Book club tonight at 19:30");
      await expect(rowButton).toContainText("Outside content");

      await axe(page, '[data-look="new"]');

      // Touch target sizing >= 44px across the new-look surface
      const small = await page.locator('[data-look="new"]').evaluate((scope) =>
        [...scope.querySelectorAll<HTMLElement>("a[href], button")]
          .filter((el) => el.offsetParent)
          .map((el) => ({ name: el.getAttribute("aria-label") ?? el.textContent?.trim(), box: el.getBoundingClientRect() }))
          .filter(({ box }) => box.height < 44 || box.width < 44)
          .map(({ name, box }) => `${name}: ${Math.round(box.width)}x${Math.round(box.height)}`),
      );
      expect(small).toEqual([]);

      // Keyboard Enter opens Inspect
      await rowButton.focus();
      await page.keyboard.press("Enter");

      const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
      await expect(dialog).toBeVisible();
      await expect(dialog).toHaveCSS("opacity", "1");
      await expect(dialog).toHaveAttribute("data-look", "new");
      await expect(dialog.locator("blockquote")).toHaveText("Book club tonight at 19:30. Bring chapter 7 and the notes from Alex!");
      await expect(dialog.locator("[data-inspect-effect]")).toHaveText(
        'Approving queues this exact text to send to “Book club”. Refusing sends nothing.',
      );
      await expect(dialog).toContainText("Alex asked in your DM to let Book club know.");
      await expect(dialog).toContainText("Drafted after Dom read outside content");
      await expect(dialog).not.toContainText("Expires in 2 h");

      // Secondary diagnostics sit collapsed under Details
      const details = dialog.locator("details");
      await expect(details).not.toHaveAttribute("open", "");
      await details.locator("summary").click();
      await expect(details).toHaveAttribute("open", "");
      await expect(details).toContainText("Destination chat");
      await expect(details).toContainText("Book club");
      await expect(details).toContainText("Leak score 0/3");
      await expect(details).toContainText("Triggered by");
      await details.locator("summary").click();
      await expect(details).not.toHaveAttribute("open", "");

      await expect(dialog.getByRole("button", { name: "Approve", exact: true })).toBeVisible();
      await expect(dialog.getByRole("button", { name: "Refuse", exact: true })).toBeVisible();

      await axe(page, '[role="dialog"]');

      // Tab to Approve and press Enter
      const approve = dialog.getByRole("button", { name: "Approve", exact: true });
      for (let i = 0; i < 6 && !(await approve.evaluate((el) => el === document.activeElement)); i++) {
        await page.keyboard.press("Tab");
      }
      await expect(approve).toBeFocused();
      await page.keyboard.press("Enter");

      const status = dialog.getByRole("status");
      await expect(status).toContainText("Approved and queued to send.");
      await expect(status).toBeFocused();
      await expect(dialog.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
      await expect(dialog.getByRole("button", { name: "Refuse", exact: true })).toHaveCount(0);
      await expect(page.locator("[data-waiting-live]")).toContainText("Approved and queued to send.");

      // Escape closes Inspect and returns focus cleanly to the settled item
      await page.keyboard.press("Escape");
      await expect(dialog).toBeHidden();
      const settled = page.locator("#settled-p0000000000000a1");
      await expect(settled).toBeVisible();
      await expect(settled).toContainText("Approved · Queued to send");
      await expect(settled).toBeFocused();
      expect(server.effects).toEqual(["approved:p0000000000000a1@book-r1"]);
    });
  });
}

test.describe("held message entry points, deep links, refuse, and G1/G2", () => {
  test.use({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });

  test("Escape without deciding returns focus to row; Refuse settles cleanly", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    await server.install(page);

    await page.goto("/app/waiting");
    const row = page.getByRole("button", { name: /Start a conversation in "Weekend crew"/ });
    await row.focus();
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog", { name: 'Start a conversation in "Weekend crew"' });
    await expect(dialog).toContainText("Held opener");
    await expect(dialog).toContainText("Checked by Jev");
    await expect(dialog).toContainText("Goes out only if nobody writes there first");

    // Closing without deciding returns focus to that exact row
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(row).toBeFocused();
    expect(server.effects).toEqual([]);

    // Re-open and Refuse
    await page.keyboard.press("Enter");
    await dialog.getByRole("button", { name: "Refuse", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Refused. Nothing will be sent.");
    await expect(page.locator("[data-waiting-live]")).toContainText("Refused. Nothing will be sent.");
    await page.keyboard.press("Escape");

    const settled = page.locator("#settled-p0000000000000a2");
    await expect(settled).toBeVisible();
    await expect(settled).toContainText("Refused");
    await expect(settled).toBeFocused();
    expect(server.effects).toEqual(["rejected:p0000000000000a2@crew-r1"]);
  });

  test("entry points: Owner DM, Today, and Telegram deep links select the exact held item", async ({ page }) => {
    await lookOn(page);
    await page.clock.setFixedTime(PREVIEW_NOW);
    const server = await createServer(page);
    await server.install(page);

    // Both entry points must select the same card from their respective summaries.
    const waiting = {
      count: 2, decisions: 2, automatic_sends: 0,
      items: [{
        label: "Message to another chat",
        detail: 'Send a message to "Book club"',
        title: 'Send a message to "Book club"',
        units: 1,
        mode: "requires_decision",
        target: { type: "proposal", publicId: "p0000000000000a1" },
      }],
    };
    await page.route("**/api/home", async route => {
      const data = await (await route.fetch()).json();
      await route.fulfill({ json: { ...data, waiting: { ...data.waiting, ...waiting } } });
    });
    await chatWaiting(page, waiting);

    // 1. Entry point: Owner's DM view (/app -> DomNow panel)
    await page.goto("/app");
    const dmLink = page.getByRole("link", { name: /Send a message to "Book club"/ });
    await expect(dmLink).toHaveAttribute("href", "/app/waiting?proposal=p0000000000000a1");
    await dmLink.click();
    await expect(page).toHaveURL(/\/app\/waiting\?proposal=p0000000000000a1$/);
    await expect(page.getByRole("dialog", { name: 'Send a message to "Book club"' })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: /Send a message to "Book club"/ })).toHaveAttribute("aria-current", "true");

    // 2. Entry point: Today view (/app/today -> Waiting for you card)
    await page.goto("/app/today");
    const todayOpen = page.locator('[aria-labelledby="waiting-title"]').getByRole("link", { name: "Open: Message to another chat" });
    await expect(todayOpen).toHaveAttribute("href", "/app/waiting?proposal=p0000000000000a1");
    await todayOpen.click();
    await expect(page).toHaveURL(/\/app\/waiting\?proposal=p0000000000000a1$/);
    await expect(page.getByRole("dialog", { name: 'Send a message to "Book club"' })).toBeVisible();
    await page.keyboard.press("Escape");

    // 3. Telegram deep link with legacy numeric ID
    await page.goto("/app/waiting?proposal=42");
    await expect(page.getByRole("dialog", { name: 'Send a message to "Book club"' })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: /Send a message to "Book club"/ })).toHaveAttribute("aria-current", "true");

    // 4. Malformed deep link shows GoneNote without asking ?id=
    const askedWithId: string[] = [];
    page.on("request", (req) => {
      const url = new URL(req.url());
      if (url.pathname === "/api/waiting" && url.searchParams.has("id")) askedWithId.push(url.search);
    });
    await page.goto("/app/waiting?proposal=12abc");
    await expect(page.getByRole("status").filter({ hasText: "That proposal is gone." })).toBeVisible();
    expect(askedWithId).toEqual([]);
  });

  test("G1/G2: changed revision refreshes Inspect for re-review; lost 502 reconciles without double-send", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    await server.install(page);

    await page.goto("/app/waiting");
    await page.getByRole("button", { name: /Send a message to "Book club"/ }).click();
    const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
    await expect(dialog.locator("blockquote")).toContainText("19:30");

    // Backend revises the held message before the owner clicks Approve
    server.cards[0] = bookClubCard("Book club tonight at 20:00 instead. Bring chapter 7!", "book-r2");
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();

    await expect(dialog.getByRole("alert")).toContainText("Changed since you looked");
    await expect(dialog.locator("blockquote")).toContainText("20:00 instead");
    expect(server.effects).toEqual([]);

    // Re-approving sends the new revision (book-r2)
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Approved and queued to send.");
    expect(server.posts.map((p) => p.body.revision)).toEqual(["book-r1", "book-r2"]);
    expect(server.effects).toEqual(["approved:p0000000000000a1@book-r2"]);
  });

  test("G2 lost write: 502 reconciles via GET /api/waiting without retrying /decide", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    await server.install(page, { lose: 502 });

    await page.goto("/app/waiting");
    await page.getByRole("button", { name: /Send a message to "Book club"/ }).click();
    const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
    await dialog.getByRole("button", { name: "Refuse", exact: true }).click();

    await expect(dialog.getByRole("status")).toContainText("Connection dropped. Dom's records show this was settled: Refused.");
    expect(server.posts).toHaveLength(1);
    expect(server.effects).toEqual(["rejected:p0000000000000a1@book-r1"]);
  });

  test("P1: cached r1 refreshed to r2 while Inspect is open sends r1 (never r2 unseen) and refreshes both cross_chat and other proposals", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    server.cards.push(printerCard("192.0.2.10", "192.0.2.20", "printer-r1"));
    const controls = await server.install(page);

    // Populate remembered cache with r1
    await page.goto("/app/waiting");
    await expect(page.getByRole("button", { name: /Send a message to "Book club"/ })).toBeVisible();
    await page.getByRole("link", { name: "Today" }).click();
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();

    // Backend changes both cards to r2 while we navigate back; hold the fresh read so Inspect opens on cached r1 first
    server.cards[0] = bookClubCard("Book club moved to Friday 19:30.", "book-r2");
    server.cards[2] = printerCard("192.0.2.10", "192.0.2.99", "printer-r2");
    controls.holdNextRead = true;
    // Wait for the active task too. Its status includes “Waiting for you” but it links to Tasks.
    await expect(page.getByRole("link", { name: /Active task · Waiting for you/ })).toBeVisible();
    await page.getByRole("link", { name: /^Waiting for you/ }).and(page.locator('a[href="/app/waiting"]')).click();
    await page.getByRole("button", { name: /Send a message to "Book club"/ }).click();

    const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
    await expect(dialog.locator("blockquote")).toContainText("Bring chapter 7");

    // Let the background refresh bring r2 in while Inspect is open on r1
    await controls.waitForHeldRead();
    await page.waitForTimeout(100);
    // Visible Inspect still shows r1
    await expect(dialog.locator("blockquote")).toContainText("Bring chapter 7");

    // Approve MUST send r1 (never r2 unseen), triggering "changed" and refreshing Inspect to r2
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("alert")).toContainText("Changed since you looked");
    await expect(dialog.locator("blockquote")).toContainText("moved to Friday");
    expect(server.posts.map((p) => p.body.revision)).toEqual(["book-r1"]);
    expect(server.effects).toEqual([]);

    // Re-approve sends r2 and settles
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Approved and queued to send.");
    expect(server.posts.map((p) => p.body.revision)).toEqual(["book-r1", "book-r2"]);
    await page.keyboard.press("Escape");

    // Other proposal kind (lan_address) also updates its snapshot on "changed"
    await page.getByRole("button", { name: /The printer moved/ }).click();
    const printerDialog = page.getByRole("dialog", { name: "The printer moved" });
    server.cards[1] = printerCard("192.0.2.10", "192.0.2.120", "printer-r3");
    await printerDialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(printerDialog.getByRole("alert")).toContainText("Changed since you looked");
    await expect(printerDialog).toContainText("192.0.2.120");
    await printerDialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(printerDialog.getByRole("status")).toContainText("Approved");
  });

  test("P2 outcomes & P3 failed-delivery glyph: both fail, 4xx, approval=pending, confirmed still pending, and Not sent glyph", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    const controls = await server.install(page, { lose: 502, failReads: false });

    await page.goto("/app/waiting");

    // 1. Both POST (502) and reconcile GET (500) fail -> unconfirmed wording + P3 Refresh button
    await page.getByRole("button", { name: /Send a message to "Book club"/ }).click();
    const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
    controls.failReads = true;
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("status")).toHaveText("Couldn't confirm what happened. Reload to check.");
    await expect(dialog.getByRole("status")).not.toContainText("still waiting");
    await page.keyboard.press("Escape");

    // P3: stale view has a >= 44px Refresh button that recovers when clicked
    const refreshBtn = page.getByRole("button", { name: "Refresh", exact: true });
    await expect(refreshBtn).toBeVisible();
    expect(await refreshBtn.evaluate((el) => el.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
    controls.failReads = false;
    await refreshBtn.click();
    await expect(refreshBtn).toBeHidden();

    // 2. Lost POST where server did NOT apply (still pending in fresh GET) -> inspectProblem, Approve & Refuse stay visible
    // Re-seed cards so Book club is still pending on server
    server.cards = [bookClubCard("Book club tonight at 19:30. Bring chapter 7 and the notes from Alex!", "book-r1")];
    server.settled = [];
    await page.goto("/app/waiting");
    await page.getByRole("button", { name: /Send a message to "Book club"/ }).click();
    // Simulate POST dropping before reaching server by intercepting once
    await page.route("**/api/waiting/decide", (route) => route.abort("connectionreset"), { times: 1 });
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("alert")).toContainText("Dom's records show this message is still waiting");
    await expect(dialog.getByRole("button", { name: "Approve", exact: true })).toBeVisible();
    await expect(dialog.getByRole("button", { name: "Refuse", exact: true })).toBeVisible();

    // 3. 4xx refusal -> inspectProblem, Approve & Refuse stay visible
    await page.route("**/api/waiting/decide", (route) => route.fulfill({ status: 422, json: { detail: "Cannot send right now." } }), { times: 1 });
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("alert")).toContainText("Cannot send right now.");
    await expect(dialog.getByRole("button", { name: "Approve", exact: true })).toBeVisible();

    // 4. approval: "pending" -> inspectProblem, Approve & Refuse stay visible
    await page.route(
      "**/api/waiting/decide",
      (route) => route.fulfill({ json: { ...server.view(), ok: false, approval: "pending", message: "Waiting on leak check." } }),
      { times: 1 },
    );
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("alert")).toContainText("Waiting on leak check.");
    await expect(dialog.getByRole("button", { name: "Approve", exact: true })).toBeVisible();

    // 5. Normal approval with delivery: "failed" -> P3 StatusGlyph must be "failed" (not "done")
    controls.lose = false;
    controls.delivery = "failed";
    await dialog.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Approved, but the message will not be sent.");
    await page.keyboard.press("Escape");
    const settled = page.locator("#settled-p0000000000000a1");
    await expect(settled).toContainText("Approved · Not sent");
    await expect(settled.locator("[data-status]")).toHaveAttribute("data-status", "failed");
  });

  test("P2 Classic pendingSend link & new-look deep-link edge cases (in-page navigation, filter reset, cached onMount failure)", async ({ page }) => {
    const server = await createServer(page);
    server.sending = [
      {
        id: 7,
        proposal_id: "p000000000000047",
        title: "Book club",
        text: "See you at 19:30!",
        reason: "Alex asked in your DM.",
        kind: "message",
        seconds_left: 25,
      },
    ];
    server.cards = server.cards.filter((card) => card.id !== "p0000000000000a2");
    server.settled = [settledRow(openerCard("crew-r1"), "rejected")];
    const controls = await server.install(page);

    await page.addInitScript(() => localStorage.getItem("dom-look") || localStorage.setItem("dom-look", "classic"));
    // 1. Classic look: pendingSend deep link selects #waiting-send-7 without GoneNote
    await page.goto("/app/waiting?proposal=p000000000000047");
    await expect(page.locator("#waiting-send-7")).toBeFocused();
    await expect(page.getByText("That proposal is gone")).toHaveCount(0);

    // 2. New look deep-link edge cases
    await lookOn(page);
    await page.goto("/app/waiting");
    // Apply a filter first
    await page.getByRole("combobox", { name: "Kind" }).selectOption("lan_address");
    await expect(page.getByRole("button", { name: /Send a message to "Book club"/ })).toHaveCount(0);

    // In-page navigation to a deep link resets filters and opens Inspect
    await page.evaluate(() => {
      history.pushState({}, "", "/app/waiting?proposal=p0000000000000a1");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByRole("dialog", { name: 'Send a message to "Book club"' })).toBeVisible();
    await expect(page.getByRole("combobox", { name: "Kind" })).toHaveValue("");

    // (a) In-page Back/Forward to a settled item closes previous Inspect and reveals settled row
    await page.evaluate(() => {
      history.pushState({}, "", "/app/waiting?proposal=p0000000000000a2");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.locator("#settled-p0000000000000a2")).toBeFocused();

    // (a) In-page navigation back to pending then to malformed closes Inspect and shows GoneNote
    await page.evaluate(() => {
      history.pushState({}, "", "/app/waiting?proposal=p0000000000000a1");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByRole("dialog", { name: 'Send a message to "Book club"' })).toBeVisible();
    await page.evaluate(() => {
      history.pushState({}, "", "/app/waiting?proposal=bad!");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("status").filter({ hasText: "That proposal is gone." })).toBeVisible();

    // (b) When remembered cache exists and a load fails on arrival via ?proposal=, do NOT falsely show GoneNote
    await page.goto("/app/waiting");
    await expect(page.getByRole("button", { name: /Send a message to "Book club"/ })).toBeVisible();
    await page.getByRole("link", { name: "Today" }).click();
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    controls.failReads = true;
    await page.evaluate(() => {
      history.pushState({}, "", "/app/waiting?proposal=p0000000000000a1");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await page.waitForTimeout(150);
    await expect(page.getByText("That proposal is gone.")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Refresh", exact: true })).toBeVisible();
  });
});

test.describe("phone Inspect layout (390x844)", () => {
  test.use({ viewport: { width: 390, height: 844 }, colorScheme: "light" });

  test("effect sits above the pinned action footer on first open, long text scrolls inside its region, and risk warnings stay visible", async ({ page }) => {
    await lookOn(page);
    const server = await createServer(page);
    server.cards = [
      bookClubCard("Book club tonight at 19:30. Bring chapter 7 and the notes from Alex!", "book-r1"),
      {
        type: "proposal",
        id: "p0000000000000a9",
        kind: "cross_chat",
        label: "Message to another chat",
        title: 'Send a message to "Book club"',
        revision: "long-r1",
        text: "Please check the long agenda before tonight: ".repeat(14) + "see you at the library annex.",
        reason: "Alex asked in your DM to share the full agenda.",
        leak_score: null,
      } as Proposal,
    ];
    await server.install(page);

    await page.goto("/app/waiting");
    await page.getByRole("button", { name: /Bring chapter 7/ }).click();

    const dialog = page.getByRole("dialog", { name: 'Send a message to "Book club"' });
    await expect(dialog).toBeVisible();
    await expect(dialog).toHaveCSS("opacity", "1");

    // 1. Short fixture: effect's bottom edge sits strictly above the action footer's top edge
    const effect = dialog.locator("[data-inspect-effect]");
    const approve = dialog.getByRole("button", { name: "Approve", exact: true });
    await expect(effect).toBeVisible();
    await expect(approve).toBeVisible();
    const effectBox = await effect.boundingBox();
    const footerBox = await approve.evaluate((btn) => btn.parentElement!.getBoundingClientRect());
    expect(effectBox).not.toBeNull();
    expect(effectBox!.y + effectBox!.height).toBeLessThanOrEqual(footerBox.top);
    await expect(dialog.locator("details")).not.toHaveAttribute("open", "");
    await axe(page, '[role="dialog"]');
    await page.keyboard.press("Escape");

    // 2. Long text + missing leak check: risk warning visible above quote on first open (no scroll), body scrolls, action footer pinned
    await page.getByRole("button", { name: /Please check the long agenda/ }).click();
    await expect(dialog).toBeVisible();
    await expect(dialog).toHaveCSS("opacity", "1");
    const warning = dialog.getByRole("alert");
    await expect(warning).toContainText("Leak check unavailable");

    const metrics = await dialog.evaluate((dlg) => {
      const scroller = dlg.querySelector<HTMLElement>(".overflow-y-auto")!;
      const scrollerRect = scroller.getBoundingClientRect();
      const warningRect = dlg.querySelector<HTMLElement>('[role="alert"]')!.getBoundingClientRect();
      const quoteRect = dlg.querySelector<HTMLElement>("blockquote")!.getBoundingClientRect();
      const footer = dlg.querySelector<HTMLElement>(":scope > .border-t")!.getBoundingClientRect();
      return {
        scrollHeight: scroller.scrollHeight,
        clientHeight: scroller.clientHeight,
        scrollerTop: scrollerRect.top,
        warningTop: warningRect.top,
        warningBottom: warningRect.bottom,
        quoteTop: quoteRect.top,
        footerTop: footer.top,
        footerBottom: footer.bottom,
        viewportHeight: window.innerHeight,
      };
    });
    expect(metrics.warningTop).toBeGreaterThanOrEqual(metrics.scrollerTop);
    expect(metrics.warningBottom).toBeLessThanOrEqual(metrics.footerTop);
    expect(metrics.warningBottom).toBeLessThanOrEqual(metrics.quoteTop);
    expect(metrics.scrollHeight).toBeGreaterThan(metrics.clientHeight);
    expect(metrics.footerBottom).toBeLessThanOrEqual(metrics.viewportHeight);
    await page.screenshot({ path: "/tmp/held-message-long-390x844.png" });
  });
});

async function chatWaiting(page: Page, waiting: Record<string, unknown>) {
  await page.route("**/api/chats/list", async route => {
    const data = await (await route.fetch()).json();
    Object.assign(data.summary.waiting, waiting);
    await route.fulfill({ json: data });
  });
}

test("Owner DM keeps two held targets distinct across room switches", async ({ page }) => {
  await lookOn(page);
  const server = await createServer(page);
  await server.install(page);
  const items = server.cards.map(({ id, label, title }) => ({
    label, title: label, detail: title, units: 1, mode: "requires_decision", target: { type: "proposal", publicId: id },
  }));
  await chatWaiting(page, { count: 2, decisions: 2, items });
  await page.goto("/app");
  await page.locator("#talk-draft").fill("Sample DM draft");
  const rooms = page.getByRole("navigation", { name: "Chats" });
  await rooms.getByRole("link", { name: /^Weekend crew/ }).click();
  await expect(page.locator("#talk-note")).toBeVisible();
  await expect(page.locator('a[href*="waiting?proposal="]')).toHaveCount(0);
  await rooms.getByRole("link", { name: /^Dom/ }).click();
  for (const card of server.cards) {
    await expect(page.locator("#talk-draft")).toHaveValue("Sample DM draft");
    const link = page.getByRole("link", { name: card.title, exact: true });
    await expect(link).toHaveAttribute("href", "/app/waiting?proposal=" + card.id);
    await link.click();
    await expect(page.getByRole("dialog", { name: card.title, exact: true })).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(1);
    await page.goBack();
  }
});
