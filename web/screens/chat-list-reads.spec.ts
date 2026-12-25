import { expect, test, type Page, type Route } from "@playwright/test";
import type { ChatList, ChatsData } from "../src/lib/api";

// The chat list's reads on Chat, in both looks, when /api/chats/list answers slowly, out of order, badly or never.
// Every read is held here until the test answers it, the page's clock moves only when the test moves it on, and the
// page records each title its header showed, so a title that must never appear is checked without waiting for it.
// tests/list-reads.test.ts checks the same rules on their own.
const GROUP = -4001; // "Weekend crew" in the preview
const TICK = 15_000; // Chat.svelte's PANEL_MS
const GONE = "This chat"; // the header's name for a chat the list doesn't have

const sameSite = { headers: { "Sec-Fetch-Site": "same-origin" } };
const read = async <T>(page: Page, path: string) => (await (await page.request.get(path, sameSite)).json()) as T;

class HeldReads {
  /** Every read the page began, in order. */
  readonly begun: Route[] = [];
  private slots: PromiseWithResolvers<Route>[] = [];

  private constructor(private base: ChatList) {}

  static async on(page: Page): Promise<HeldReads> {
    const held = new HeldReads(await read<ChatList>(page, "/api/chats/list"));
    await page.route("**/api/chats/list", (route) => {
      held.begun.push(route);
      held.slot(held.begun.length).resolve(route);
    });
    return held;
  }

  private slot(n: number) {
    return (this.slots[n - 1] ??= Promise.withResolvers<Route>());
  }

  /** The page's nth read (from 1), once it has begun. */
  nth = (n: number) => this.slot(n).promise;

  /** How many reads the page has begun. A request of the test's own goes last, so one just begun has been seen. */
  async count(page: Page) {
    await page.evaluate(() => fetch("/api/shell"));
    return this.begun.length;
  }

  /** Answer the nth read: the group under `title`, or a list it is no longer in. Returns once the page has it. */
  async answer(n: number, title: string | null) {
    const route = await this.nth(n);
    const chats = this.base.chats.flatMap((chat) => (chat.id !== GROUP ? [chat] : title === null ? [] : [{ ...chat, title }]));
    await route.fulfill({ json: { ...this.base, chats } });
    await (await route.request().response())!.finished();
  }

  async fail(n: number) {
    await (await this.nth(n)).fulfill({ status: 500, json: { detail: "No list" } });
  }
}

/** The titles the header has shown, in order, each once per change. */
const shown = (page: Page) => page.evaluate(() => (window as unknown as { titles: string[] }).titles);
const cut = (page: Page, route: Route) => page.waitForEvent("requestfailed", (request) => request === route.request());

for (const look of ["new", "classic"] as const) {
  const header = (page: Page, title: string) =>
    look === "new" ? page.locator("[data-chat-title]").getByText(title, { exact: true }) : page.getByRole("button", { name: `Switch chat: ${title}`, exact: true });

  test.describe(`${look} look`, () => {
    test.use({ viewport: { width: 1280, height: 900 } });

    test.beforeEach(async ({ page }) => {
      await page.clock.install();
      await page.addInitScript((name) => {
        localStorage.setItem("dom-look", name);
        const titles: string[] = [];
        Object.assign(window, { titles });
        new MutationObserver(() => {
          const at = document.querySelector("[data-chat-title], [aria-label^='Switch chat: ']");
          const title = at?.getAttribute("aria-label")?.replace("Switch chat: ", "") ?? at?.textContent;
          if (title && title !== titles.at(-1)) titles.push(title);
        }).observe(document, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["aria-label"] });
      }, look);
    });

    test("every answer slower than the timer still shows", async ({ page }) => {
      const reads = await HeldReads.on(page);
      await page.goto(`/app?chat=${GROUP}`);
      await reads.nth(1);
      // Each read is answered only once the timer has begun the next.
      for (const n of [1, 2, 3]) {
        await page.clock.fastForward(TICK);
        await reads.nth(n + 1);
        await reads.answer(n, `Slow list ${n}`);
        await expect(header(page, `Slow list ${n}`)).toBeVisible();
      }
    });

    test("a late answer never brings back a removed chat, its photo or its header", async ({ page }) => {
      const reads = await HeldReads.on(page);
      await page.goto(`/app?chat=${GROUP}`);
      await reads.answer(1, "Before");
      await expect(header(page, "Before")).toBeVisible();
      const photos = page.locator(`img[src^="/api/chats/photo?chat_id=${GROUP}"]`);
      await expect(photos).toHaveCount(look === "new" ? 2 : 0); // the classic look has initials only
      // The new look lists every room beside the chat: a removed one leaves that list too.
      const roomLink = page.getByRole("navigation", { name: "Chats" }).locator(`a[href$="chat=${GROUP}"]`);
      if (look === "new") await expect(roomLink).toHaveCount(1);

      await page.clock.fastForward(TICK);
      await reads.nth(2); // still has the group, and answers last
      await page.clock.fastForward(TICK);
      await reads.answer(3, null);
      await expect(header(page, GONE)).toBeVisible();
      await expect(photos).toHaveCount(0);
      if (look === "new") await expect(roomLink).toHaveCount(0);
      await reads.answer(2, "Late");
      if (look === "new") await expect(roomLink).toHaveCount(0);

      // A newer answer that names the group again is shown, and it comes straight after the removal.
      await page.clock.fastForward(TICK);
      await reads.answer(4, "Back again");
      await expect(header(page, "Back again")).toBeVisible();
      expect((await shown(page)).slice(-3)).toEqual(["Before", GONE, "Back again"]);
    });

    test("leaving a group cuts off the reads that began before it", async ({ page }) => {
      const reads = await HeldReads.on(page);
      const chats = await read<ChatsData>(page, "/api/chats");
      await page.route("**/api/chats/action", (route) =>
        route.fulfill({ json: { ...chats, chats: chats.chats.filter((chat) => chat.id !== GROUP), message: "Left the group." } }));
      await page.goto(`/app?chat=${GROUP}`);
      await reads.answer(1, "Before");
      if (look === "new") await page.getByRole("button", { name: "Chat info", exact: true }).click();
      await page.clock.fastForward(TICK);
      const older = cut(page, await reads.nth(2));

      await page.getByRole("button", { name: "Leave Before" }).click();
      await page.getByRole("alertdialog").getByRole("button", { name: "Leave group" }).click();
      await older;
      await reads.answer(3, null);
      await expect(header(page, GONE)).toBeVisible();
      expect((await shown(page)).slice(-2)).toEqual(["Before", GONE]);
    });

    test("reads that never answer stop at two, then are cut off so the timer can ask again", async ({ page }) => {
      const reads = await HeldReads.on(page);
      await page.goto(`/app?chat=${GROUP}`);
      const first = cut(page, await reads.nth(1));
      await page.clock.fastForward(TICK);
      await reads.nth(2);
      await page.clock.fastForward(TICK); // 30 s: both are out, so the timer waits
      await page.clock.fastForward(TICK); // 45 s
      expect(await reads.count(page)).toBe(2);
      await page.clock.fastForward(TICK); // 60 s: the first is cut off
      await first;
      await page.clock.fastForward(TICK);
      await reads.answer(3, "Recovered");
      await expect(header(page, "Recovered")).toBeVisible();
    });

    test("a failed read is tried again at the next tick", async ({ page }) => {
      const reads = await HeldReads.on(page);
      await page.goto(`/app?chat=${GROUP}`);
      await reads.fail(1);
      if (look === "new") await expect(page.getByText("Couldn't load your chats.")).toBeVisible();
      await page.clock.fastForward(TICK);
      await reads.answer(2, "Recovered");
      await expect(header(page, "Recovered")).toBeVisible();
      await expect(page.getByText("Couldn't load your chats.")).toHaveCount(0);
      // A later failure keeps the list that was there.
      await page.clock.fastForward(TICK);
      await reads.fail(3);
      await page.clock.fastForward(TICK);
      await reads.nth(4);
      await expect(header(page, "Recovered")).toBeVisible();
    });

    test("leaving Chat cuts off its reads and stops the timer", async ({ page }) => {
      const reads = await HeldReads.on(page);
      await page.goto(`/app?chat=${GROUP}`);
      const first = cut(page, await reads.nth(1));
      await page.clock.fastForward(TICK);
      const second = cut(page, await reads.nth(2));
      await page.evaluate(() => {
        history.pushState({}, "", "/app/today");
        dispatchEvent(new PopStateEvent("popstate"));
      });
      await Promise.all([first, second]);
      await page.clock.fastForward(TICK);
      expect(await reads.count(page)).toBe(2);
    });
  });
}

test("Try again replaces the reads still out", async ({ page }) => {
  await page.clock.install();
  const reads = await HeldReads.on(page);
  await page.goto(`/app?chat=${GROUP}`);
  const first = cut(page, await reads.nth(1));
  await page.clock.fastForward(TICK);
  await reads.fail(2);
  await page.getByRole("navigation", { name: "Chats" }).getByRole("button", { name: "Try again" }).click();
  await first;
  await reads.answer(3, "Tried again");
  await expect(page.locator("[data-chat-title]")).toHaveText("Tried again");
});

test("opening the classic switcher replaces the reads still out", async ({ page }) => {
  await page.clock.install();
  await page.addInitScript(() => localStorage.setItem("dom-look", "classic"));
  const reads = await HeldReads.on(page);
  await page.goto(`/app?chat=${GROUP}`);
  const first = cut(page, await reads.nth(1));
  await page.getByRole("button", { name: `Switch chat: ${GONE}` }).click();
  await first;
  await reads.answer(2, "Fresh");
  await expect(page.getByRole("dialog", { name: "Chats" }).getByRole("link", { name: /^Fresh/ })).toBeVisible();
});
