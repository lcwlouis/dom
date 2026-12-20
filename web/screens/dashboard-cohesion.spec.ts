import { expect, test, type Page } from "@playwright/test";

// When simulating an empty queue, keep the shell and the page on the same snapshot.
async function quietShell(page: Page) {
  await page.route("**/api/shell", async route => {
    const data = await (await route.fetch()).json();
    data.waiting = 0;
    Object.assign(data.queue, { count: 0, decisions: 0, automatic_sends: 0 });
    Object.assign(data.status, { line: "away", href: "/app/today", tone: "idle" });
    await route.fulfill({ json: data });
  });
}

test("the shell badge matches Today and Waiting on an unchanged queue", async ({page}) => {
  const read = async (path: string) => {
    const response = await page.request.get("/api/" + path, { headers: { "Sec-Fetch-Site": "same-origin" } });
    expect(response.ok()).toBe(true);
    return response.json();
  };
  const shell = await read("shell");
  const home = await read("home");
  const waiting = await read("waiting");
  expect(shell.waiting).toBeGreaterThan(0);
  expect(home.waiting.count).toBe(shell.waiting);
  expect(waiting.decisions + waiting.automatic_sends).toBe(shell.waiting);
});

for (const [width, height] of [[1280, 760], [1440, 800], [768, 900], [375, 568], [390, 600]]) {
  for (const scheme of ["light", "dark"] as const) {
    test(`dashboard layout ${width} ${scheme}`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
      await page.addInitScript(() => {
        localStorage.setItem("dom-look", "new");
        localStorage.setItem("dom-sidebar", "collapsed");
      });
      await page.clock.setFixedTime(new Date("2026-11-22T20:30:00Z"));
      const capture = async (name: string) => {
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
        if (process.env.DOM_SHOTS_DIR) {
          await page.screenshot({path: `${process.env.DOM_SHOTS_DIR}/${name}-${width}-${scheme}.png`, animations: "disabled"});
        }
      };
      await page.goto("/app/system");
      const firstRole = page.locator('[aria-controls="chat-details"]');
      await expect(firstRole).toBeVisible();
      const shell = page.locator(".dashboard-new");
      const canvas = await shell.evaluate(el => getComputedStyle(el).backgroundColor);
      await expect(page.locator("#main .look-surface")).toHaveCSS("background-color", canvas);
      expect((await firstRole.boundingBox())!.y).toBeLessThan(height * 0.4);
      await expect(page.getByRole("navigation", { name: "Settings pages" })).toHaveCount(0);
      const settings = page.getByRole("navigation", { name: "Settings sections" });
      await expect(settings.getByRole("link", { name: "Setup" })).toHaveCount(0);
      if (width < 640) await expect(page.getByText("Task needs you", {exact:true})).toBeVisible();
      const wholeTabs = async () => {
        await page.evaluate(() => document.fonts.ready);
        const links = settings.getByRole("link");
        await expect(links.first()).toBeVisible();
        expect(await links.evaluateAll(nodes => nodes.every(node => {
          const bounds = node.closest("ul")!.getBoundingClientRect();
          const box = node.getBoundingClientRect();
          return box.left >= bounds.left && box.right <= bounds.right;
        }))).toBe(true);
      };
      await wholeTabs();
      const agent = page.locator('[aria-labelledby="acp-title"] summary').first();
      await expect(agent).toBeVisible();
      await expect(page.getByRole("link", { name:/Setup guide/ })).toHaveCount(0);
      await agent.click();
      await expect(page.getByRole("link", { name:/Setup guide/ }).first()).toHaveAttribute("href", /models-and-providers.md#subscription-agents-pilot$/);
      await agent.click();
      await page.locator('[aria-controls="embedding-details"]').click();
      await expect(page.locator("#embedding-details")).toBeVisible();
      await page.locator('[aria-controls="embedding-details"]').click();
      await capture("settings");
      await settings.getByRole("button", { name: "More settings sections" }).click();
      await page.getByRole("menuitem", { name: "Setup" }).click();
      await expect(page.locator("#setup-required")).toBeVisible();
      await expect(settings.getByRole("button", { name: "More settings sections" })).toContainText("Setup");
      await wholeTabs();
      await capture("setup");
      await quietShell(page);
      await page.route("**/api/home", async route => {
        const data = await (await route.fetch()).json();
        Object.assign(data.waiting, { count: 0, decisions: 0, automatic_sends: 0, items: [] });
        data.desktop.task = null;
        data.vibe.title = "";
        data.vibe.description = "";
        data.vibe.history = [];
        data.vibe.notice = null;
        data.presence.state = "offline";
        data.activity = "idle";
        // One quiet day like the empty queue, plus longer days where the calendar must grow independently.
        if (width === 1280) data.surfacing = [];
        else data.surfacing = data.surfacing.filter((item: {id: string}) => item.id !== "now");
        await route.fulfill({json:data});
      });
      await page.goto("/app/today");
      await expect(page.locator("#waiting-title")).toBeVisible();
      await expect(page.locator("#schedule-title")).toBeVisible();
      await expect(page.getByText("Nothing waiting", { exact: true })).toBeVisible();
      await expect(page.locator("#main .look-surface")).toHaveCSS("background-color", canvas);
      await expect(page.locator('[aria-labelledby="presence-title"]')).toBeVisible();
      if (width >= 1024) {
        const waiting = (await page.locator('[aria-labelledby="waiting-title"]').boundingBox())!;
        const presence = (await page.locator('[aria-labelledby="presence-title"]').boundingBox())!;
        expect(presence.y - waiting.y - waiting.height).toBeLessThanOrEqual(18);
      }
      await expect(page.getByText(/Google Calendar is disconnected/)).toBeVisible();
      const today = page.getByRole("navigation", {name:"Today pages"});
      await expect(today.getByRole("link", {name:"Tasks"})).toBeVisible();
      await expect(today.getByRole("link", {name:"Agenda"})).toBeVisible();
      await capture("today");
      if (width === 375) {
        await today.getByRole("button", { name:"More today pages" }).click();
        await expect(page.getByRole("menuitem", {name:"Between chats"})).toBeVisible();
        await expect(page.getByRole("menuitem", { name: /^(Today|Tasks|Agenda)$/ })).toHaveCount(0);
        await page.keyboard.press("Escape");
      }
      if (width === 390) {
        await page.locator('[aria-labelledby="schedule-title"]').getByRole("button", { name: "Dismiss" }).click();
        await page.reload();
        await expect(page.locator("#schedule-title")).toBeVisible();
        await expect(page.getByText("Checking calendar…")).toHaveCount(0);
        await expect(page.getByText(/Google Calendar is disconnected/)).toHaveCount(0);
        await page.goto("/app/work/reminders");
        await page.getByRole("button", { name: "Show setup on Today" }).click();
        await page.goto("/app/today");
        await expect(page.getByText(/Google Calendar is disconnected/)).toBeVisible();
      }
      await page.unroute("**/api/shell");
      await page.goto("/app");
      const list = page.getByRole("navigation", { name: "Chats" });
      if (width < 768) await page.getByRole("button", { name: "All chats" }).click();
      await list.getByRole("link", { name: /^Weekend crew/ }).click();
      const field = page.locator("#talk-note");
      await expect(field).toBeEnabled();
      await expect(field).not.toBeFocused();
      await expect(page.getByRole("log")).toBeVisible();
      await capture("chat");
      if (width === 375) {
        const log = page.getByRole("log");
        await expect(log).toHaveCSS("mask-image", /linear-gradient/);
        await log.evaluate(node => node.scrollTop = 0);
        await expect(log).toHaveCSS("mask-image", "none");
      }
      await field.focus();
      await expect(field).toHaveCSS("outline-style", "none");
      await expect(page.locator("[data-composer] fieldset")).toHaveCSS("outline-style", "solid");
    });
  }
}

test("chat photos follow their room and missing photos fall back to initials", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  const jpeg = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 32;
    const ctx = canvas.getContext("2d")!;
    ctx.fillStyle = "#427950";
    ctx.fillRect(0, 0, 32, 32);
    return canvas.toDataURL("image/jpeg").split(",")[1];
  });
  await page.route("**/api/chats/photo?*", async route => {
    const room = new URL(route.request().url()).searchParams.get("chat_id");
    await route.fulfill(room === "-4001" ? { contentType: "image/jpeg", body: Buffer.from(jpeg, "base64") } : { status: 204 });
  });
  await page.goto("/app");
  const rooms = page.getByRole("navigation", { name: "Chats" });
  const group = rooms.getByRole("link", { name: /^Weekend crew/ });
  const friend = rooms.getByRole("link", { name: /^DM with Alex/ });
  await expect(group.locator("img")).toHaveJSProperty("naturalWidth", 32);
  await expect(group.locator("img")).toHaveCSS("opacity", "1");
  await expect(friend.getByText("AL", { exact: true })).toBeVisible();
  await group.click();
  await expect(page.locator("[data-talk-card] img").first()).toHaveJSProperty("naturalWidth", 32);
  await friend.click();
  await expect(page.locator("[data-chat-title]")).toHaveText("DM with Alex");
  await expect(page.locator("[data-talk-card] img[src^='/api/chats/photo']")).toHaveCSS("opacity", "0");
  await expect(page.locator("#talk-note")).not.toBeFocused();
});

for (const width of [375, 1280]) {
  test(`secondary pages share the shell and keep one navigation strip at ${width}`, async ({ page }) => {
    await page.setViewportSize({width, height: width === 375 ? 568 : 760});
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
    let edge: number | undefined;
    for (const path of ["/memory", "/memory?files=1", "/memory/world", "/work/briefs", "/work/files", "/work/library"]) {
      await page.goto("/app" + path);
      const title = page.locator("main h1");
      const library = page.getByRole("navigation", { name: "Library sections" });
      await expect(library).toBeVisible();
      await expect(library.locator('a[aria-current="page"]')).toHaveCount(1);
      await expect(page.getByRole("navigation", { name: "Library pages" })).toHaveCount(0);
      const box = (await title.boundingBox())!;
      edge ??= box.x;
      expect(box.x).toBe(edge);
      expect(box.y).toBeLessThan(90);
      if (path.includes("files=1")) {
        const warning = page.getByText(/Journal files are fiction/);
        await expect(warning).toBeVisible();
        expect((await warning.boundingBox())!.y).toBeGreaterThan((await library.boundingBox())!.y);
      }
    }
    await page.goto("/app/search?q=train");
    await expect(page.getByRole("search")).toHaveCount(1);
    await expect(page.locator("#search-page-query")).toHaveValue("train");
    if (width === 375) {
      await page.getByRole("button", {name: /^Menu/}).click();
      const menu = page.getByRole("navigation", {name: "Menu"});
      await expect(menu).toBeVisible();
      await expect(menu.locator('a[href="/app/system"]')).toHaveCount(1);
      await expect(menu.locator('a[href="/app/today"]')).toHaveCount(1);
      await expect(page.getByRole("dialog")).toHaveAttribute("data-look", "new");
    }
  });
}

test("on a short phone the task summary has its own line above Inspect and Cancel", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 568 });
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  await page.goto("/app/work");
  const row = page.locator("[data-active-build-row]");
  const inspect = row.getByRole("button", { name: "Inspect" });
  await expect(inspect).toBeVisible();
  await expect(page.getByRole("link", {name:/viewer/i})).toHaveCount(1);
  const summary = (await row.locator(":scope > div").first().boundingBox())!;
  expect(summary.width).toBeGreaterThan(270);
  expect(summary.y + summary.height).toBeLessThanOrEqual((await inspect.boundingBox())!.y);
  await expect(row.getByRole("button", {name: "Cancel task"})).toBeVisible();
});

test("an open room refreshes removed and restored photos in both places", async ({ page }) => {
  await page.clock.install();
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  const jpeg = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 32;
    return canvas.toDataURL("image/jpeg").split(",")[1];
  });
  let available = true;
  await page.route("**/api/chats/photo?*", route => route.fulfill(available
    ? { contentType: "image/jpeg", body: Buffer.from(jpeg, "base64") }
    : { status: 204 }));
  await page.goto("/app?chat=-4001");
  const photos = page.locator('img[src^="/api/chats/photo?chat_id=-4001"]');
  const loaded = async (width: number) => {
    await expect(photos).toHaveCount(2);
    await expect(photos.last()).toHaveAttribute("src", (await photos.first().getAttribute("src"))!);
    for (const photo of await photos.all()) {
      await expect(photo).toHaveJSProperty("naturalWidth", width);
      await expect(photo).toHaveCSS("opacity", width ? "1" : "0");
    }
  };
  await loaded(32);
  const original = await photos.first().getAttribute("src");
  available = false;
  await page.clock.fastForward(240_000);
  await expect(photos.first()).toHaveAttribute("src", original!);
  await page.clock.fastForward(70_000);
  await loaded(0);
  available = true;
  await page.clock.fastForward(310_000);
  await loaded(32);
});

test("a late chat list cannot restore a revoked room or its header", async ({ page }) => {
  await page.clock.install();
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  await page.goto("/app?chat=-4001");
  const group = page.getByRole("navigation", {name:"Chats"}).getByRole("link", {name:/^Weekend crew/});
  const title = page.locator("[data-chat-title]");
  await expect(group).toBeVisible();
  await expect(title).toHaveText("Weekend crew");
  let delayedRequest = true;
  const delayed = Promise.withResolvers<void>();
  const started = Promise.withResolvers<void>();
  await page.route("**/api/chats/list", async route => {
    const list = await (await route.fetch()).json();
    if (delayedRequest) {
      delayedRequest = false;
      started.resolve();
      await delayed.promise;
    } else {
      list.chats = list.chats.filter((chat: {id: number}) => chat.id !== -4001);
    }
    await route.fulfill({ json: list });
  });
  await page.clock.fastForward(15_000);
  await started.promise;
  await page.clock.fastForward(15_000);
  await expect(group).toHaveCount(0);
  await expect(title).toHaveText("This chat");
  const oldResponse = page.waitForResponse("**/api/chats/list");
  delayed.resolve();
  await (await oldResponse).finished();
  await page.clock.runFor(50);
  await expect(group).toHaveCount(0);
  await expect(title).toHaveText("This chat");
  await expect(page.locator('img[src^="/api/chats/photo?chat_id=-4001"]')).toHaveCount(0);
});

test("walkthrough keeps navigation names consistent and avoids nested scrolling in task results", async ({page}) => {
  await page.setViewportSize({width:1280, height:760});
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  await page.goto("/app/work/reminders");
  await expect(page.locator('main nav a[aria-current="page"]')).toHaveText("Agenda");
  await page.goto("/app/work");
  const list = page.locator("[data-pane]").first();
  await expect(list).toHaveCSS("overflow-y", "visible");
  const filter = page.getByRole("button", {name:"Status", exact:true});
  await filter.click();
  await expect(page.getByRole("group", {name:"Status"}).getByRole("button", {name:"Done",exact:true})).toBeVisible();
  await filter.click();
  const first = list.locator("[data-strip]").first();
  await first.click();
  await expect(first).toHaveAttribute("aria-expanded","true");
  const detailId = await first.getAttribute("aria-controls");
  const detail = page.locator(`section[id="${detailId}"]`);
  await expect(detail).toHaveCSS("position","sticky");
  await expect(detail.locator(".overflow-auto")).toHaveCount(0);
  if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/task.png",animations:"disabled"});
  await page.goto("/app/system/access");
  await expect(page.getByRole("tab",{name:"Action & site rules"})).toBeVisible();
});

test("an empty Waiting page has one empty message without redundant filters", async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  await quietShell(page);
  await page.route(/\/api\/waiting(\?.*)?$/, async route => {
    const view = await (await route.fetch()).json();
    Object.assign(view, { cards:[], chats:[], sending:[], desktop_permissions:[], secret_requests:[], active_builds:[], decisions:0, automatic_sends:0 });
    await route.fulfill({json:view});
  });
  await page.goto("/app/waiting");
  await expect(page.getByText(/Nothing is waiting/)).toHaveCount(1);
  await expect(page.getByRole("heading",{name:"Waiting for you"})).toHaveCount(1);
  await expect(page.getByRole("group",{name:"Filter what's waiting"})).toHaveCount(0);
  if (process.env.DOM_SHOTS_DIR) await page.screenshot({path:process.env.DOM_SHOTS_DIR + "/waiting.png",animations:"disabled"});
});

for (const reducedMotion of ["no-preference", "reduce"] as const) {
  test(`loading placeholders skip the first paint and still appear on slow reads (${reducedMotion})`, async ({page}) => {
    await page.emulateMedia({reducedMotion});
    await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
    await page.goto("/app/system");
    await expect(page.locator('[aria-controls="chat-details"]')).toBeVisible();
    let release!: () => void;
    const hold = new Promise<void>(resolve => { release = resolve; });
    await page.route(url => url.pathname === "/api/setup", async route => {
      await hold;
      await route.fulfill({status:503, json:{detail:"Checklist unavailable"}});
    });
    await page.getByRole("button", {name:"More settings sections"}).click();
    await page.evaluate(() => {
      const main = document.querySelector("main")!;
      const observer = new MutationObserver(() => {
        const panel = main.querySelector("[data-skeleton]");
        if (!panel) return;
        observer.disconnect();
        main.dataset.initialInk = getComputedStyle(panel).opacity;
      });
      observer.observe(main, {childList:true, subtree:true});
    });
    await page.getByRole("menuitem", {name:"Setup"}).click();
    const panel = page.locator("main [data-skeleton]").first();
    try {
      await expect(page.getByText("Loading the checklist…")).toBeAttached();
      await expect(page.locator("main")).toHaveAttribute("data-initial-ink", "0");
      await expect(panel).toHaveCSS("opacity", "1");
      if (reducedMotion === "reduce") await expect(panel.locator(".skeleton").first()).toHaveCSS("animation-name", "none");
    } finally {
      release();
    }
    await expect(page.getByText("Couldn't load the checklist")).toBeVisible();
    await expect(panel).toHaveCount(0);
  });
}

test("the desktop rail gets out of the way on navigation and the canvas stays put at scroll boundaries", async ({page}) => {
  await page.addInitScript(() => {
    localStorage.setItem("dom-look", "new");
    localStorage.setItem("dom-sidebar", "collapsed");
  });
  await page.goto("/app/today");
  const rail = page.locator("aside").first();
  const settings = rail.getByRole("link", {name:"Settings"});
  await settings.hover();
  await expect(rail).toHaveAttribute("data-peek", "true");
  await settings.click({position:{x:12,y:18}});
  await expect(page.locator('[aria-controls="chat-details"]')).toBeVisible();
  await expect(rail).not.toHaveAttribute("data-peek", "true", {timeout:1200});
  await expect(page.locator("html")).toHaveCSS("overscroll-behavior-y", "none");
  await page.setViewportSize({width:375,height:568});
  await expect(page.locator("html")).toHaveCSS("overscroll-behavior-y", "auto");
});

test("thread context distinguishes the next turn from backlog and a blocked trim", async ({page}) => {
  await page.setViewportSize({width:375,height:740});
  await page.route("**/api/system/context", async route => {
    const data = await (await route.fetch()).json();
    data.budget.budget_tokens = 32000;
    const raw = { ...data.chats[0].windows[0], events: 480, tokens: 48000, percent: 150 };
    data.chats[0].windows = [
      { ...raw, label: "Backlog", thread_id:-8, next_tokens:18000, trim_blocked:false },
      { ...raw, label: "Unread", thread_id:-9, next_tokens:48000, trim_blocked:true },
    ];
    await route.fulfill({json:data});
  });
  await page.goto("/app/system/context");
  const chat = page.locator("[data-mobile-row] > button").first();
  await expect(chat).toContainText("Waiting for memory");
  await chat.click();
  const backlog = page.getByRole("region", {name:"Window, Backlog"});
  await expect(backlog).toContainText("18,000 of 32,000");
  await expect(backlog).toContainText("48,000 tokens before trimming");
  await expect(backlog).toContainText("Chat-wide events");
  const unread = page.getByRole("region", {name:"Window, Unread"});
  await expect(unread).toContainText("150%");
  await expect(unread).toContainText("waiting for memory");
});

test("Plugins opens the chosen shared group page in its own tab", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 700 });
  const plugin = { name: "cards", available: true, status: "approved", group_page: true,
    hash: "a".repeat(64), network: false, storage: false, uploads: 0, page: false, test_run: null };
  await page.route("**/api/system/plugins", route => route.fulfill({ json: {
    pages_on: true, panels: [], notices: {}, plugins: [plugin, { ...plugin, name: "books" }],
    shares: ["North", "South", "Friend"].map((chat, i) => ({ id: String(i).repeat(22), chat,
      plugin: plugin.name, scope: i === 2 ? "friend_dm" : "group", expires_at: "2030-01-01T12:00:00Z" })),
  }}));
  let posted: unknown;
  await page.route("**/api/system/plugins/page-link", route => {
    posted = route.request().postDataJSON();
    return route.fulfill({ json: { url: "https://apps.example.com/o/example" } });
  });
  await page.context().route("https://apps.example.com/**", route => route.fulfill({ body: "Group page" }));
  await page.goto("/app/system/plugins");
  await expect(page.getByText(/Ask Dom to share this page/)).toHaveCount(1);
  await expect(page.getByRole("button", { name: /Open cards in/ })).toHaveCount(2);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
  const popup = page.waitForEvent("popup");
  await page.getByRole("button", { name: "Open cards in South" }).click();
  const tab = await popup;
  await expect(tab).toHaveURL("https://apps.example.com/o/example");
  expect(await tab.evaluate(() => window.opener === null)).toBe(true);
  expect(posted).toEqual({ name: "cards", share_id: "1".repeat(22) });
  await tab.close();
});
