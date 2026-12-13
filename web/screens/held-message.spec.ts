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
  settled: WaitingData["settled"] = [];
  posts: { path: string; body: Record<string, unknown> }[] = [];
  effects: string[] = [];

  constructor(readonly base: WaitingData) {}

  view(linked: string | null = null): WaitingData {
    return {
      ...this.base,
      kind: "",
      source: "",
      kinds: ["cross_chat"],
      sources: ["dm"],
      source_labels: { dm: "Your DM" },
      chats: [],
      sending: [],
      desktop_permissions: [],
      secret_requests: [],
      cards: this.cards,
      settled: this.settled,
      count: this.cards.length,
      decisions: this.cards.length,
      automatic_sends: 0,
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

  async install(page: Page, { legacyNumber = "42", lose = false }: { legacyNumber?: string; lose?: boolean | number } = {}) {
    await page.route(/\/api\/waiting(\?.*)?$/, async (route) => {
      const id = new URL(route.request().url()).searchParams.get("id");
      const resolved = id === legacyNumber ? "p0000000000000a1" : null;
      await route.fulfill({ json: this.view(resolved) });
    });
    await page.route("**/api/waiting/decide", async (route) => {
      const body = route.request().postDataJSON();
      this.posts.push({ path: "/api/waiting/decide", body });
      const answer = this.decide(body);
      if (lose === true) return route.abort("connectionreset");
      if (typeof lose === "number") return route.fulfill({ status: lose, contentType: "text/html", body: "<h1>Bad gateway</h1>" });
      await route.fulfill({ json: answer });
    });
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
      await expect(dialog).toContainText("Destination chat");
      await expect(dialog).toContainText("Book club");
      await expect(dialog).toContainText("Why it is held");
      await expect(dialog).toContainText("outside content");
      await expect(dialog).toContainText("Leak score 0/3");
      await expect(dialog).toContainText("Triggered by");
      await expect(dialog).toContainText("Alex asked in your DM to let Book club know.");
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

    // Override /api/home so Owner's DM and Today list the exact held item target
    const homeBase = await (await page.request.get("/api/home")).json();
    await page.route("**/api/home", async (route) => {
      await route.fulfill({
        json: {
          ...homeBase,
          waiting: {
            ...homeBase.waiting,
            count: 2,
            decisions: 2,
            automatic_sends: 0,
            items: [
              {
                label: "Message to another chat",
                detail: 'Send a message to "Book club"',
                title: 'Send a message to "Book club"',
                units: 1,
                mode: "requires_decision",
                target: { type: "proposal", publicId: "p0000000000000a1" },
              },
            ],
          },
        },
      });
    });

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
});
