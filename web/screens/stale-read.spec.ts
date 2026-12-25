import { test } from "./classic";
import { expect, type Page, type Route } from "@playwright/test";
import type { PendingSend, WaitingCard, WaitingData } from "../src/lib/api";

// Late reads never overwrite newer state (G2, i132). Waiting is the fixture: its list is answered here, by a small
// fake of the server that records every write it was asked for and every effect it carried out, so each test can say
// what the page shows, how many effects were asked for, and where focus ends up.
const CHANGED = "This changed since you looked, or this view is out of date. Review the current version.";
type Proposal = Extract<WaitingCard, { type: "proposal" }>;
const crew = (text: string, revision: string): Proposal => ({
  type: "proposal", id: "p00000000000000e", kind: "cross_chat", label: "Message to another chat", title: "Tell the crew about Saturday",
  revision, text, reason: "The owner asked Dom to share the plan.", leak_score: 0,
}) as Proposal;
const printer: Proposal = {
  type: "proposal", id: "p00000000000000d", kind: "lan_address", label: "LAN address change", title: "The printer moved",
  revision: "printer-r1", old: "192.0.2.10", new: "192.0.2.20", address_name: "printer", places: ["config.toml"], macs: [],
} as Proposal;
const settledRow = (card: Proposal, status: "approved" | "rejected") => ({
  id: card.id, label: card.label, status, outcome: status, title: card.title, created_at: "2026-11-22T20:31:00+00:00",
});
const send = (id: number, title: string, seconds: number | null): PendingSend => ({
  id, proposal_id: `p0000000000000${40 + id}`, title, text: `A note for ${title}.`, reason: "You asked Dom to tell them.", kind: "message", seconds_left: seconds,
});

class FakeWaiting {
  cards: Proposal[] = [crew("Heads up: the train on Saturday leaves at 9 am.", "crew-r1"), printer];
  sending: PendingSend[] = [];
  settled: WaitingData["settled"] = [];
  /** Every write the page sent, in order. */
  posts: { path: string; body: Record<string, unknown> }[] = [];
  /** What actually happened: approvals and cancellations carried out. */
  effects: string[] = [];
  reads = 0;
  shellReads = 0;
  /** The next list read is held here instead of answered, with the list as it stood when it was asked. */
  holdNext = false;
  held: { route: Route; view: WaitingData } | null = null;
  /** With `hold`, each write's answer waits here until the test lets it go. */
  heldPost: (() => Promise<void>) | null = null;

  constructor(readonly base: WaitingData) {}

  view(kind = ""): WaitingData {
    const cards = kind ? this.cards.filter((card) => card.kind === kind) : this.cards;
    return {
      ...this.base, kind, source: "", kinds: ["cross_chat", "lan_address"], sources: ["telegram"], source_labels: { telegram: "Telegram" }, chats: [], desktop_permissions: [], secret_requests: [],
      cards, sending: this.sending, settled: this.settled, count: cards.length + this.sending.length,
      decisions: cards.length, automatic_sends: this.sending.length, linked: null,
    };
  }

  /** The decide route as dom/web/api_waiting.py answers it: a stale revision decides nothing. */
  decide(body: { id: string; decision: string; revision?: string; kind?: string }) {
    const card = this.cards.find((item) => item.id === body.id);
    if (!card) return { ok: false, message: "already handled", approval: "handled", delivery: null, current: null, ...this.view(body.kind) };
    if (card.revision !== body.revision) return { ok: false, message: CHANGED, approval: "changed", delivery: null, current: card, ...this.view(body.kind) };
    this.settle(card, body.decision === "approve" ? "approved" : "rejected");
    const approved = body.decision === "approve";
    return { ok: true, message: approved ? "Approved" : "Rejected", approval: approved ? "approved" : "rejected", delivery: approved ? "queued" : null, current: null, ...this.view(body.kind) };
  }

  settle(card: Proposal, status: "approved" | "rejected") {
    this.cards = this.cards.filter((item) => item.id !== card.id);
    this.settled = [settledRow(card, status), ...this.settled];
    this.effects.push(`${status} ${card.id}@${card.revision}`);
  }

  /** `lose`: the server does the work, then the page never reads its answer (the connection drops, or a 5xx such as a
   * proxy's 502 comes back instead). `hold`: each answer waits for `heldPost`. */
  async install(page: Page, { lose = false, hold = false }: { lose?: boolean | number; hold?: boolean } = {}) {
    await page.route(/\/api\/waiting(\?.*)?$/, async (route) => {
      this.reads++;
      const view = this.view(new URL(route.request().url()).searchParams.get("kind") ?? "");
      if (this.holdNext) {
        this.holdNext = false;
        this.held = { route, view };
        return;
      }
      await route.fulfill({ json: view });
    });
    await page.route("**/api/waiting/*", async (route) => {
      const path = new URL(route.request().url()).pathname;
      const body = route.request().postDataJSON();
      this.posts.push({ path, body });
      let answer: object;
      if (path.endsWith("/decide")) answer = this.decide(body);
      else if (path.endsWith("/cancel-send")) {
        const item = this.sending.find((row) => row.id === body.id);
        if (item) {
          this.sending = this.sending.filter((row) => row !== item);
          this.effects.push(`cancelled ${item.id}`);
        }
        answer = { ok: !!item, message: item ? "Cancelled. Nothing was sent." : "Too late: it was already sent.", ...this.view(body.kind) };
      } else return route.fallback();
      // A lost answer: the server did the work, but the page never hears back.
      if (lose === true) return route.abort("connectionreset");
      if (lose) return route.fulfill({ status: lose, contentType: "text/html", body: "<h1>Bad gateway</h1>" });
      if (hold) {
        this.heldPost = () => route.fulfill({ json: answer });
        return;
      }
      await route.fulfill({ json: answer });
    });
    await page.route("**/api/shell", async (route) => {
      this.shellReads++;
      await route.fallback();
    });
  }
}

async function fake(page: Page): Promise<FakeWaiting> {
  return new FakeWaiting(await (await page.request.get("/api/waiting")).json());
}
const card = (page: Page, title: string) => page.getByRole("group", { name: new RegExp(title) });
const toastWith = (page: Page, text: string) => page.getByRole("status").filter({ hasText: text });
const kept = (page: Page) => page.evaluate(() => (window as unknown as { __domKeptSize(): number }).__domKeptSize());

test.describe("late reads never overwrite newer state", () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test("a list read that began before an approve and answers after it never brings the card back", async ({ page }) => {
    const server = await fake(page);
    await server.install(page);
    await page.goto("/app/waiting");
    await expect(card(page, "Tell the crew about Saturday")).toBeVisible();

    // Narrowing to one kind asks for the list again; that read is held, with the card still pending in it.
    server.holdNext = true;
    await page.getByRole("combobox", { name: "Kind" }).selectOption("cross_chat");
    await expect.poll(() => server.held !== null).toBe(true);
    const shellBefore = server.shellReads;
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, "Approved")).toBeVisible();
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();

    // The held read answers now, from before the approve.
    await server.held!.route.fulfill({ json: server.held!.view });
    await page.waitForTimeout(300);
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();
    await expect(page.getByText("Nothing is waiting for you")).toBeVisible();
    expect(server.posts.filter((post) => post.path.endsWith("/decide"))).toHaveLength(1);
    expect(server.effects).toEqual(["approved p00000000000000e@crew-r1"]);
    expect(server.shellReads).toBeGreaterThan(shellBefore); // the sidebar's count is asked again after the write
    // the card left with nothing after it on the filtered list: focus goes to the page's heading, not the body
    await expect(page.getByRole("heading", { level: 1, name: "Waiting for you" })).toBeFocused();
  });

  test("a read for a filter the owner has since changed is dropped when it answers", async ({ page }) => {
    const server = await fake(page);
    await server.install(page);
    await page.goto("/app/waiting");
    await expect(card(page, "The printer moved")).toBeVisible();
    server.holdNext = true;
    const kind = page.getByRole("combobox", { name: "Kind" });
    await kind.selectOption("cross_chat"); // held
    await expect.poll(() => server.held !== null).toBe(true);
    await kind.selectOption(""); // answered at once: every kind
    await expect(card(page, "The printer moved")).toBeVisible();
    await server.held!.route.fulfill({ json: server.held!.view }); // the older filter's answer, late
    await page.waitForTimeout(300);
    await expect(card(page, "The printer moved")).toBeVisible();
    await expect(card(page, "Tell the crew about Saturday")).toBeVisible();
  });

  test("an item settled in Telegram between load and click shows how it was settled, never a success here", async ({ page }) => {
    const server = await fake(page);
    await server.install(page);
    await page.goto("/app/waiting");
    await expect(card(page, "Tell the crew about Saturday")).toBeVisible();

    server.settle(server.cards[0], "rejected"); // the owner said no from Telegram meanwhile
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, "already handled")).toBeVisible();
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();
    const row = page.locator("#settled-p00000000000000e");
    await expect(row).toBeVisible();
    await expect(row).toContainText("rejected");
    await expect(row).toBeFocused();
    await expect(toastWith(page, "Approved")).toHaveCount(0);
    expect(server.posts.filter((post) => post.path.endsWith("/decide"))).toHaveLength(1);
    expect(server.effects).toEqual(["rejected p00000000000000e@crew-r1"]); // Telegram's, and nothing from the page
  });

  test("a draft edited while open is shown as it is now and needs a fresh review before it can be approved", async ({ page }) => {
    const server = await fake(page);
    await server.install(page);
    await page.goto("/app/waiting");
    await expect(card(page, "Tell the crew about Saturday")).toContainText("leaves at 9 am");

    server.cards[0] = crew("Heads up: the train on Saturday leaves at 10 am now.", "crew-r2");
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, CHANGED)).toBeVisible();
    const shown = card(page, "Tell the crew about Saturday");
    await expect(shown).toContainText("leaves at 10 am now");
    await expect(shown).not.toContainText("leaves at 9 am");
    await expect(shown.getByRole("alert")).toContainText("changed since you looked");
    await expect(page.locator("#waiting-proposal-p00000000000000e")).toBeFocused();
    expect(server.effects).toEqual([]);

    // Approving now names the version on screen, and that one goes through, once.
    await shown.getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, "Approved")).toBeVisible();
    const decides = server.posts.filter((post) => post.path.endsWith("/decide"));
    expect(decides.map((post) => post.body.revision)).toEqual(["crew-r1", "crew-r2"]);
    expect(server.effects).toEqual(["approved p00000000000000e@crew-r2"]);
    // the next card takes focus
    await expect(page.locator("#waiting-proposal-p00000000000000d")).toBeFocused();
  });

  test("a send whose time runs out is asked about again at zero, and a late cancel never claims it was cancelled", async ({ page }) => {
    await page.clock.install({ time: new Date("2026-11-22T20:30:00Z") });
    const server = await fake(page);
    server.cards = [];
    server.sending = [send(7, "Weekend crew", 3), send(8, "Book club", 60)];
    await server.install(page);
    await page.goto("/app/waiting");
    const crewSend = card(page, "To Weekend crew");
    await expect(crewSend.getByRole("timer")).toContainText(/Goes out by itself in [1-3] s/);

    // Time's up: the worker sends it, the button stops offering a cancel, and the page asks again a moment later.
    server.sending = server.sending.filter((row) => row.id !== 7);
    await page.clock.fastForward(3_000);
    await expect(crewSend.getByRole("timer")).toContainText("Sending now");
    await expect(crewSend.getByRole("button", { name: "Cancel send" })).toBeDisabled();
    const reads = server.reads;
    await page.clock.fastForward(2_000);
    await expect.poll(() => server.reads).toBeGreaterThan(reads);
    await expect(crewSend).toBeHidden();
    await expect(page.getByText(/Cancelled/)).toHaveCount(0);

    // The other one goes out while the page still offers its cancel: the answer says so, and nothing claims a cancel.
    server.sending = [];
    const club = card(page, "To Book club");
    await club.getByRole("button", { name: "Cancel send" }).click();
    await expect(toastWith(page, "Too late: it was already sent.")).toBeVisible();
    await expect(club).toBeHidden();
    await expect(page.getByText(/Cancelled/)).toHaveCount(0);
    expect(server.posts.filter((post) => post.path.endsWith("/cancel-send"))).toHaveLength(1);
    expect(server.effects).toEqual([]);
    await expect(page.getByRole("heading", { level: 1, name: "Waiting for you" })).toBeFocused();
  });

  test("a write whose answer is lost reads the list again to see what happened, and never sends it twice", async ({ page }) => {
    const server = await fake(page);
    await server.install(page, { lose: true });
    await page.goto("/app/waiting");
    await expect(card(page, "Tell the crew about Saturday")).toBeVisible();

    const reads = server.reads;
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, "No answer came back")).toBeVisible();
    await expect(toastWith(page, "Couldn't reach Dom")).toHaveCount(0); // one toast: what the fresh read found
    expect(server.reads).toBeGreaterThan(reads); // reconciled with a fresh read
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();
    const row = page.locator("#settled-p00000000000000e");
    await expect(row).toContainText("approved");
    await expect(row).toBeFocused();
    await expect(toastWith(page, "Approved")).toHaveCount(0);
    expect(server.posts.filter((post) => post.path.endsWith("/decide"))).toHaveLength(1);
    expect(server.effects).toEqual(["approved p00000000000000e@crew-r1"]);
  });

  test("a write that went through but came back as a proxy's 502 is read again, not shown as refused", async ({ page }) => {
    const server = await fake(page);
    await server.install(page, { lose: 502 });
    await page.goto("/app/waiting");
    await expect(card(page, "Tell the crew about Saturday")).toBeVisible();
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect(toastWith(page, "No answer came back")).toBeVisible();
    await expect(toastWith(page, "Request failed")).toHaveCount(0);
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();
    await expect(page.locator("#settled-p00000000000000e")).toContainText("approved");
    expect(server.posts.filter((post) => post.path.endsWith("/decide"))).toHaveLength(1);
    expect(server.effects).toEqual(["approved p00000000000000e@crew-r1"]);
  });

  test("focus the owner moved elsewhere while an answer was on its way stays where they put it", async ({ page }) => {
    const server = await fake(page);
    await server.install(page, { hold: true });
    await page.goto("/app/waiting");
    await card(page, "Tell the crew about Saturday").getByRole("button", { name: "Approve" }).click();
    await expect.poll(() => server.heldPost !== null).toBe(true);
    const kind = page.getByRole("combobox", { name: "Kind" });
    await kind.focus(); // on to something else while the approve is answered
    await server.heldPost!();
    await expect(toastWith(page, "Approved")).toBeVisible();
    await expect(card(page, "Tell the crew about Saturday")).toBeHidden();
    await page.waitForTimeout(200);
    await expect(kind).toBeFocused();
    expect(server.effects).toEqual(["approved p00000000000000e@crew-r1"]);
  });
});

test("identical reads in flight together share one request", async ({ page }) => {
  await page.goto("/app/waiting");
  await expect(page.getByRole("heading", { level: 1, name: "Waiting for you" })).toBeVisible();
  let asked = 0;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  await page.route("**/api/shell", async (route) => {
    asked++;
    await gate;
    await route.fallback();
  });
  // Three refreshes of the shell at once (a page change, the poll and a tab coming back): one request.
  await page.evaluate(() => {
    for (let i = 0; i < 3; i++) document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.waitForTimeout(200);
  release();
  await page.waitForTimeout(200);
  expect(asked).toBe(1);
});

test("a read with its own signal, aborted as its page closes, holds up no other read of the same path", async ({ page }) => {
  // The chat page reads /api/chats with its own signal; leaving it aborts that read while All chats asks for the same path.
  let first = true;
  await page.route("**/api/chats", async (route) => {
    if (first) {
      first = false;
      return; // never answered: aborted when the chat page closes
    }
    await route.fallback();
  });
  await page.goto("/app");
  await expect.poll(() => first).toBe(false);
  await page.evaluate(() => { history.pushState({}, "", "/app/chats"); dispatchEvent(new PopStateEvent("popstate")); });
  await expect(page.locator("#vibe-title")).toBeVisible();
  await page.unrouteAll({ behavior: "ignoreErrors" }); // the unanswered read never ends by itself
});

test("signing out forgets the remembered reads and reads nothing more, without the expired screen", async ({ page }) => {
  await page.route("**/api/shell", async (route) => {
    const answer = await (await route.fetch()).json();
    await route.fulfill({ json: { ...answer, session: true } });
  });
  await page.route("**/api/logout", (route) => route.fulfill({ status: 204, body: "" }));
  await page.route("**/app/login", (route) => route.fulfill({ status: 204 })); // a 204 leaves the page in place, to see what it does after
  await page.goto("/app/system/access");
  await expect.poll(() => kept(page)).toBeGreaterThan(0);
  const after: string[] = [];
  let out = false;
  page.on("request", (request) => out && request.url().includes("/api/") && after.push(request.url()));
  await page.getByRole("button", { name: "Sign out of this browser" }).click();
  await expect.poll(() => kept(page)).toBe(0);
  out = true;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); // the shell would ask again
  await page.waitForTimeout(300);
  expect(after).toEqual([]);
  await expect(page.getByText("Dashboard access expired")).toHaveCount(0);
});

test("setup mode's writes don't ask for the shell, which it doesn't serve", async ({ page }) => {
  await page.route("**/api/onboarding/apply", (route) =>
    route.fulfill({ json: { ok: true, changed: true, detail: "", test: { status: "ok", detail: "", checked: true, confirmation: "", bot: "", notices: [] } } }),
  );
  let shellReads = 0;
  await page.route("**/api/shell", async (route) => {
    shellReads++;
    await route.fallback();
  });
  let applied = false;
  page.on("request", (request) => request.url().endsWith("/api/onboarding/apply") && (applied = true));
  await page.goto("/app/onboarding");
  await expect(page.getByRole("heading", { level: 1, name: "Set up Dom" })).toBeVisible();
  for (let step = 0; step < 12 && !applied; step++) {
    const save = page.getByRole("button", { name: "Save", exact: true });
    if (await save.count()) await save.click();
    else await page.getByRole("button", { name: /^(Next|Skip for now|Review and start)$/ }).first().click();
  }
  expect(applied).toBe(true);
  await page.waitForTimeout(300);
  expect(shellReads).toBe(0);
});
