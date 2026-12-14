import { expect, test, type Page } from "@playwright/test";
import { LAYERED_PORT } from "./preview";

const layered = `http://127.0.0.1:${LAYERED_PORT}/app/memory`;
const enable = (page: Page) => page.addInitScript(() => localStorage.setItem("dom-look", "new"));

for (const colorScheme of ["light", "dark"] as const) {
  for (const viewport of [{width:375,height:568}, {width:390,height:600}]) {
    test(`Library ${viewport.width} ${colorScheme}`, async ({page}) => {
      await enable(page);
      await page.setViewportSize(viewport);
      await page.emulateMedia({colorScheme});
      await page.goto(layered);
      await expect(page.locator("[data-shelf-label]")).toHaveCount(3);
      if (process.env.DOM_SHOTS_DIR) await page.screenshot({path: process.env.DOM_SHOTS_DIR + "/shelves-" + viewport.width + "-" + colorScheme + ".png"});
      const filter = page.getByRole("searchbox", {name:"Filter facts"});
      await filter.focus();
      await page.setViewportSize({...viewport, height: 340});
      await filter.fill("night shift");
      await page.keyboard.press("Tab");
      await page.keyboard.press("Enter");
      await expect(page.getByRole("dialog")).toContainText("Source:");
      await expect(page.locator("#fact-text")).toHaveCount(0);
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await page.setViewportSize(viewport);
      for (const url of [layered, layered+"/dom", "/app/memory", "/app/work/library", "/app/search?q=night"]) {
        await page.goto(url);
        await expect(page.locator("main h1")).toBeVisible();
        await expect(page.locator("main [aria-busy=true]")).toHaveCount(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
      }
    });
  }
}

test("file shelves link to review, Classic keeps its workspace", async ({page}) => {
  await page.goto("/app/memory");
  await expect(page.getByRole("button", {name:"Import memories"})).toBeVisible();
  await expect(page.locator("[data-shelf-label]")).toHaveCount(0);
  await enable(page);
  await page.reload();
  await expect(page.locator("[data-shelf-label]")).toHaveCount(3);
  await page.getByRole("region", {name:/Memory files/}).getByRole("link", {name:"Review"}).click();
  await expect(page).toHaveURL(/memory\/review/);
  await expect(page.getByText(/Memory health/i).first()).toBeVisible();
});

test("a revoked media list clears the thumbnail, expanded photo and download", async ({page}) => {
  await enable(page);
  let denied = false;
  const url = "/api/media/files/7/2";
  await page.route("**/api/media/files", route => denied ? route.fulfill({status:403,json:{detail:"Denied"}}) :
    route.fulfill({json:{files:[{chat_id:7,msg_id:2,kind:"photo",chat:"Test room",at:"2026-01-01",text:"Copper gate",stored:true,url},
      {chat_id:7,msg_id:3,kind:"photo",chat:"Test room",at:"2026-01-01",text:"Lost file",stored:true,url:"/api/media/files/7/3"}],next:null}}));
  await page.route("**"+url, route => route.fulfill({contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"/>'}));
  await page.route("**/api/media/files/7/3", route => route.fulfill({status:404}));
  await page.goto("/app/work/library");
  await expect(page.getByText("Media unavailable")).toBeVisible();
  await page.getByAltText("Copper gate").click();
  await expect(page.locator('a[download][href="'+url+'"]')).toBeVisible();
  denied = true;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByText(/Couldn't load the library/)).toBeVisible();
  await expect(page.getByAltText("Copper gate")).toHaveCount(0);
  await expect(page.locator('a[href="'+url+'"]')).toHaveCount(0);
});

test("journal starts blank and refuses the fictional entry", async ({page}) => {
  await enable(page);
  await page.goto(layered+"/dom");
  const copy = page.getByRole("button",{name:/^Copy to my page/}).first();
  const line = (await copy.getAttribute("aria-label"))!.replace("Copy to my page: ","");
  await copy.click();
  await expect(page.locator("#copy-text")).toHaveValue("");
  await page.locator("#copy-text").fill(line);
  await expect(page.getByRole("button",{name:"Save to my page"})).toBeDisabled();
});

test("a proposal decision refreshes the Inbox badge, shelves and grouped Search links", async ({page}) => {
  await enable(page);
  let accepted = false;
  const proposal = "Collects blue stamps";
  await page.route("**/layered/inbox",async route => {
    if (route.request().method() === "POST") {
      expect(route.request().postDataJSON()).toMatchObject({id:92,action:"accept"});
      accepted = true;
      return route.fulfill({json:{unit:11}});
    }
    await route.fulfill({json:{pages:[],items:accepted ? [] : [{id:92,kind:"disputed",kind_label:"Disputed",text:proposal,state:"needs_owner"}]}});
  });
  await page.route("**/layered?library=true", async route => {
    const data = await (await route.fetch()).json();
    if (accepted) data.shelf.push({...data.shelf[0],id:9001,text:proposal});
    await route.fulfill({json:data});
  });
  await page.route("**/api/search?*",route => route.fulfill({json:{query:"stamps",mode:"words",
    groups:accepted ? [{kind:"memory",label:"Memory",hits:[{title:"Test Finch",text:proposal,href:"/app/memory?page=7&fact=9001",full:true}]}] : []}}));
  await page.goto(layered+"/inbox");
  const badge = page.getByRole("navigation",{name:"Library sections"}).getByRole("link",{name:/Inbox/});
  await expect(page.getByRole("button",{name:"Use the new one"})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Memory health"})).toBeVisible();
  const before = Number((await badge.textContent())!.match(/\d+/)?.[0]);
  await page.getByRole("button",{name:"Use the new one"}).click();
  await expect(page.getByText(proposal)).toHaveCount(0);
  await expect(badge).toContainText(String(before-1));
  await page.getByRole("navigation",{name:"Library sections"}).getByRole("link",{name:"Memory"}).click();
  await expect(page.getByText(proposal)).toBeVisible();
  await page.goto(layered.replace("/memory","/search?q=stamps"));
  await expect(page.getByRole("region",{name:/Memory/}).getByRole("link",{name:/blue stamps/})).toHaveAttribute("href","/app/memory?page=7&fact=9001");
  await page.locator("main").getByRole("search").getByRole("button",{name:"Search by meaning"}).click();
  await expect(page).toHaveURL(/q=stamps&mode=meaning/);
});

test("the notes editor protects its draft on the way to Review", async ({page}) => {
  await enable(page);
  await page.goto("/app/memory?file=SOUL.md");
  await page.getByRole("tab",{name:"Edit",exact:true}).click();
  await page.locator("#memory-text").fill("A draft for the file");
  const link = page.getByRole("main").getByRole("link",{name:"Review",exact:true});
  page.once("dialog", dialog => dialog.dismiss());
  await link.click();
  await expect(page.locator("#memory-text")).toHaveValue("A draft for the file");
  page.once("dialog", dialog => dialog.accept());
  await link.click();
  await expect(page.getByRole("heading",{name:"Memory health"})).toBeVisible();
});

test("a second query aborts the previous search without replacing the new results", async ({page}) => {
  await enable(page);
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/search?q=first",async route => {
    await held;
    await route.fulfill({json:{groups:[],query:"first",mode:"keyword"}});
  });
  const started = page.waitForRequest("**/api/search?q=first");
  const cancelled = page.waitForEvent("requestfailed",{predicate:r=>r.url().endsWith("/api/search?q=first")});
  await page.goto("/app/search?q=first");
  await started;
  await page.locator("#search-page-query").fill("second");
  await page.locator("#search-page-query").press("Enter");
  await cancelled;
  release();
  await expect(page.locator("main")).toContainText("Results for “second”");
});

test("Classic journal proposals cannot be filed", async ({page}) => {
  await page.route("**/layered/inbox", route => route.fulfill({json:{pages:[],items:[
    {id:93,kind:"journal_check",kind_label:"Journal",text:"A fictional walk",state:"needs_owner"}
  ]}}));
  await page.goto(layered+"/inbox");
  await expect(page.getByText("A fictional walk")).toBeVisible();
  await expect(page.getByRole("button",{name:"File it"})).toHaveCount(0);
});

test("Back protects unsaved Library notes", async ({page}) => {
  await enable(page);
  await page.goto("/app/memory");
  await page.locator('a[href="/app/memory?file=SOUL.md"]').first().click();
  await page.getByRole("tab",{name:"Edit",exact:true}).click();
  await page.locator("#memory-text").fill("Keep this draft");
  page.once("dialog", dialog => dialog.dismiss());
  await page.evaluate(() => new Promise<void>(resolve => {
    window.addEventListener("popstate", () => resolve(), {once:true});
    history.back();
  }));
  await expect(page).toHaveURL(/file=SOUL.md/);
  await expect(page.locator("#memory-text")).toHaveValue("Keep this draft");
  page.once("dialog", dialog => dialog.accept());
  await page.evaluate(() => history.back());
  await expect(page.locator("[data-shelf-label]")).toHaveCount(3);
});

test("a stalled media refresh expires the open preview and thumbnail", async ({page}) => {
  await enable(page);
  await page.clock.install();
  let stall = false;
  await page.route("**/api/media/files", route => stall ? undefined : route.fulfill({json:{next:null,
    files:[2,3].map(id => ({chat_id:7,msg_id:id,kind:"photo",chat:"Test room",at:"2026-01-01",text:"Gate "+id,stored:true,url:"/api/media/files/7/"+id}))}}));
  await page.route("**/api/media/files/7/*", route => route.fulfill({contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"/>'}));
  await page.goto("/app/work/library");
  await page.getByAltText("Gate 2").click();
  await expect(page.locator('a[download][href*="/api/media/"]')).toBeVisible();
  stall = true;
  await page.clock.fastForward(30000);
  await page.clock.fastForward(12000);
  await expect(page.getByAltText(/^Gate/)).toHaveCount(0);
  await expect(page.locator('a[download][href*="/api/media/"]')).toHaveCount(0);
});
