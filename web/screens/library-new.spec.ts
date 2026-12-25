import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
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
      await page.getByRole("button", {name:"Edit fact"}).click();
      await expect(page.locator("#fact-text")).toBeVisible();
      const field = page.locator("#fact-text");
      const saved = await field.inputValue();
      await field.fill("Works the afternoon shift");
      const preview = page.getByRole("group", { name: "Unsaved correction" });
      await expect(preview).toContainText(saved);
      await expect(preview).toContainText("Works the afternoon shift");
      await expect(preview).toContainText("Same audience");
      await field.fill(saved);
      await expect(preview).toHaveCount(0);
      await field.focus();
      await page.keyboard.press("Tab");
      await expect(page.locator(":focus")).toBeInViewport();
      const forget = page.getByRole("button", {name:"Forget…"});
      await forget.scrollIntoViewIfNeeded();
      await expect(forget).toBeInViewport({ratio:1});
      const box = await forget.boundingBox();
      expect(box!.y + box!.height).toBeLessThan(340);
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
  await expect(page.locator("[data-shelf-label]")).toHaveCount(3);
  await page.evaluate(() => localStorage.setItem("dom-look", "classic"));
  await page.reload();
  await expect(page.getByRole("button", {name:"Import memories"})).toBeVisible();
  await expect(page.locator("[data-shelf-label]")).toHaveCount(0);
  await page.evaluate(() => localStorage.removeItem("dom-look"));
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
  const line = await page.locator("main article p").first().innerText();
  await page.getByRole("button", {name: "Write a fact"}).click();
  await expect(page.locator("#copy-text")).toHaveValue("");
  await page.locator("#copy-text").fill(line);
  await expect(page.getByRole("button",{name:"Save to my page"})).toBeDisabled();
});

test("preview names the whole change, posts its exact events and refreshes on conflict", async ({page}) => {
  await enable(page);
  let reads = 0;
  let sent: unknown;
  await page.route("**/api/memory/layered?library=true", async route => {
    const response = await route.fetch();
    const data = await response.json();
    reads++;
    data.recent = [{id:80,actor:"import",who:"Import",label:reads === 1 ? "Batch 80" : "Updated batch",at:"2026-01-01T14:02:00Z",
      events:5, can_undo:true, changes:[1,1,2,3,4].map((fact_id,i)=>({id:20+i, fact_id, summary:"Operation "+i, reverts:i<4, undo_audience:i===0 ? "Maps group" : null}))}];
    await route.fulfill({json:data});
  });
  await page.route("**/layered/undo", route => {
    sent = route.request().postDataJSON();
    return route.fulfill({status:409,json:{detail:"Conflict"}});
  });
  await page.goto(layered);
  await page.getByRole("button",{name:"Undo: Batch 80"}).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("4 changes affecting 3 facts");
  await expect(dialog.getByRole("listitem")).toHaveCount(4);
  await expect(dialog).not.toContainText("Operation 4");
  await expect(dialog).toContainText("After undo: Maps group");
  expect(sent).toBeUndefined();
  await dialog.getByRole("button",{name:"Confirm undo"}).click();
  await expect(page.getByText("Updated batch")).toBeVisible();
  expect(sent).toEqual({unit:80,partial:false,expected:[20,21,22,23]});
});

test("filter, draft, edit and undo stay on the group fact among similar people", async ({page}) => {
  await enable(page);
  const one = {id:11,page_label:"Test Finch",audience:"owner_dm",audience_label:"Private",source_kind:"owner",text:"Reads maps"};
  const two = {...one,id:12,page_label:"Test Finches",audience:"chat:-7",audience_label:"Cartographers",group:true,text:"Draws maps"};
  const event = {id:14, fact_id:12, summary:"Edit wording", reverts:true};
  const batch = {id:99,actor:"owner",who:"You",label:"Map change",at:"2026-01-01",events:1,can_undo:true,changes:[event]};
  await page.route("**/api/memory/layered?library=true", async route => {
    const data = await (await route.fetch()).json();
    data.shelf = [one,two,{...one,id:13,source_kind:"",text:"Unknown"}];
    data.recent = two.text === "Draws maps" ? [] : [batch];
    await route.fulfill({json:data});
  });
  await page.route("**/layered/fact?id=12", route => route.fulfill({json:{
    version:"seen",fact:{...two,page_id:70,layer:"warm",status:"current",policy:"ask",confirmed:true},
    sources:[],history:[],audiences:[{value:two.audience,label:two.audience_label}],pages:[{id:70,label:two.page_label}],
    forget:{history:1,pages:[two.page_label],messages:0},
  }}));
  await page.route("**/layered/fact", route => {
    expect(route.request().postDataJSON()).toEqual({id:12,version:"seen",action:"correct",value:"Draws charts"});
    two.text = "Draws charts";
    return route.fulfill({json:{unit:99}});
  });
  await page.route("**/layered/undo", route => {
    expect(route.request().postDataJSON()).toEqual({unit:99,partial:false,expected:[14]});
    two.text = "Draws maps";
    return route.fulfill({json:{unit:100}});
  });
  await page.goto(layered);
  await expect(page.getByRole("link",{name:"Review",exact:true})).toHaveAttribute("href","/app/memory/inbox");
  await expect(page.getByRole("button",{name:/Your DM 1 saved/})).toBeVisible();
  await page.getByRole("searchbox",{name:"Filter facts"}).fill("Test Finch");
  await page.getByRole("button",{name:/Groups 1 saved/}).click();
  await expect(page.getByText("Reads maps")).toHaveCount(0);
  await page.getByRole("button",{name:/Draws maps/}).click();
  await expect(page.getByRole("dialog")).toContainText("Cartographers");
  await page.getByRole("button",{name:"Edit fact"}).click();
  await expect(page.locator("#fact-audience")).toHaveValue("chat:-7");
  await page.locator("#fact-text").fill("Draws charts");
  page.once("dialog", dialog => dialog.dismiss());
  await page.keyboard.press("Escape");
  await expect(page.locator("#fact-text")).toHaveValue("Draws charts");
  await page.getByRole("button",{name:"Save wording"}).click();
  await expect(page.getByRole("dialog")).toContainText("Draws charts");
  await page.getByRole("button",{name:"Close the fact"}).click();
  await page.getByRole("button",{name:"Undo: Map change"}).click();
  await page.getByRole("button",{name:"Confirm undo"}).click();
  await expect(page.getByRole("button",{name:/Draws maps.*Cartographers/})).toBeVisible();
  await expect(page.getByRole("button",{name:/Groups 1 saved/})).toHaveAttribute("aria-pressed","true");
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
  await page.unrouteAll({ behavior: "ignoreErrors" }); // the stalled read never ends by itself
});

test("Back protects fact wording and a conflicted drawer reloads the current fact", async ({page}) => {
  await enable(page);
  let conflict = false;
  await page.route("**/layered/fact?id=*", async route => {
    const data = await (await route.fetch()).json();
    if (conflict) data.fact.text = "Another tab edited this";
    await route.fulfill({json:data});
  });
  await page.route("**/layered/fact", route => {
    conflict = true;
    return route.fulfill({status:409,json:{detail:"The saved fact changed."}});
  });
  await page.goto(layered+"/inbox");
  await page.getByRole("navigation",{name:"Library sections"}).getByRole("link",{name:"Memory"}).click();
  await page.getByRole("searchbox",{name:"Filter facts"}).fill("night shift");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await page.getByRole("button",{name:"Edit fact"}).click();
  await page.locator("#fact-text").fill("Private draft");
  page.once("dialog", dialog => dialog.dismiss());
  await page.evaluate(() => new Promise<void>(resolve => {
    window.addEventListener("popstate", () => resolve(), {once:true});
    history.back();
  }));
  await expect(page).toHaveURL(layered);
  await expect(page.locator("#fact-text")).toHaveValue("Private draft");
  await page.getByRole("button",{name:"Save wording"}).click();
  await expect(page.getByRole("dialog")).toContainText("Another tab edited this");
});

test("Dom's life has a shortcut past the journal to the life sheet and places", async ({page}) => {
  await enable(page);
  await page.goto(layered + "/dom");
  await page.getByRole("button",{name:"Life sheet and places"}).click();
  await expect(page.locator("#dom-world")).toBeFocused();
  await expect(page.locator("#dom-world")).toBeInViewport();
});

test("closing a fact never paints a second loading state", async ({page}) => {
  await enable(page);
  await page.goto(layered);
  const filter = page.getByRole("searchbox", {name:"Filter facts"});
  await filter.fill("night shift");
  await filter.press("Tab");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", {name:"Edit fact"})).toBeVisible();
  const dialog = page.getByRole("dialog");
  await dialog.evaluate(el => {
    const observer = new MutationObserver(() => {
      if (el.querySelector("[data-skeleton]")) document.body.dataset.reloaded = "yes";
    });
    observer.observe(el, {childList:true, subtree:true});
  });
  await page.getByRole("button", {name:"Close the fact"}).click();
  await expect(dialog).toHaveCount(0);
  expect(await page.locator("body").getAttribute("data-reloaded")).toBeNull();
});

test("Library waits for memory mode and recovers without reading the wrong notes", async ({ page }) => {
  const paths: string[] = [];
  page.on("request", req => paths.push(new URL(req.url()).pathname));
  await page.route("**/api/shell", route => route.fulfill({ status: 503, json: {} }), { times: 1 });
  await page.goto(layered);
  await expect(page.getByText("Couldn’t open Library")).toBeVisible();
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.locator("[data-shelf-label]")).toHaveCount(3);
  expect(paths.filter(p => p === "/api/shell")).toHaveLength(2);
  expect(paths.filter(p => p === "/api/memory/badges")).toHaveLength(1);
  expect(paths).not.toContain("/api/memory");
  expect(paths).not.toContain("/api/memory/activities");
});

test("a missing route bundle offers a reload and recovers", async ({ page }) => {
  await page.route("**/assets/Jobs-*.js", route => route.abort());
  await page.goto("/app/work/jobs");
  await expect(page.getByText("Couldn’t load this page")).toBeVisible();
  await page.unroute("**/assets/Jobs-*.js");
  await page.getByRole("button", { name: "Reload", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
});
