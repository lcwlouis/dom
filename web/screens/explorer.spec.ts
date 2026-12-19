import { expect, test, type Page } from "@playwright/test";

function entry(name: string, kind = "file") {
  return { name, kind, size: kind === "file" ? 42 : null, modified: "2026-12-01T01:02Z" };
}

async function files(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem("dom-look", "new");
    localStorage.setItem("dom-sidebar", "collapsed");
  });
  const contents: Record<string, ReturnType<typeof entry>[]> = {
    "": [entry("inbox", "dir"), entry("shared", "dir"), entry("project-notes.md"), entry("rates.csv")],
    inbox: [entry("June", "dir"), entry("schedule.py")],
    "inbox/June": [entry("schedule.py")],
    shared: [],
  };
  await page.route("**/api/files/list?*", async route => {
    const params = new URL(route.request().url()).searchParams;
    const area = params.get("area");
    const path = params.get("path")!;
    await route.fulfill({json:{
      area, path, writable: area === "workspace", entries: contents[path] ?? [entry("code.py")],
      truncated:false, mount_problem:null, full:false, project:null,
    }});
  });
  await page.route("**/api/files/preview?*", async route => {
    const path = new URL(route.request().url()).searchParams.get("path")!;
    await route.fulfill({json:{kind:"text",name:path.split("/").pop(),text:'# '+path+'\n\ndef cost(items):\n    return sum(item.amount for item in items)\n',offset:0,next_offset:null}});
  });
}

async function capture(page: Page, name: string) {
  if (process.env.DOM_SHOTS_DIR) {
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({path: process.env.DOM_SHOTS_DIR + "/" + name + ".png", animations:"disabled"});
  }
}

test("Files keeps the expanded tree and one selected path, then clears the preview on ascent", async ({page}) => {
  await page.setViewportSize({width:1280,height:760});
  await files(page);
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation", {name:"File explorer"});
  const folder = page.getByRole("navigation", {name:"Folder"});
  const inbox = tree.getByRole("button",{name:"inbox"});
  await expect(inbox).toBeVisible();
  await capture(page, "workspace");
  await inbox.press("ArrowRight");
  const june = tree.getByRole("button",{name:"June"});
  await expect(june).toBeVisible();
  await inbox.press("ArrowRight");
  await expect(june).toBeFocused();
  await june.click();
  const rows = tree.getByRole("button",{name:"schedule.py"});
  await expect(rows).toHaveCount(2);
  await rows.first().click();
  const preview = page.getByRole("region",{name:"Preview of inbox/June/schedule.py"});
  await expect(preview).toContainText("inbox/June/schedule.py");
  await expect(rows.first()).toHaveAttribute("aria-current","true");
  await capture(page, "code");
  // Keep the workstation clipboard untouched.
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {value: {
      writeText: async (value: string) => { document.body.dataset.copied = value; }
    }});
  });
  await page.getByRole("button", {name:"Copy preview"}).click();
  await expect(page.locator("body")).toHaveAttribute("data-copied", /^# inbox\/June\/schedule\.py/);
  await rows.last().click();
  await expect(preview).toHaveCount(0);
  await expect(page.locator("pre")).toContainText("inbox/schedule.py");
  await expect(folder).not.toContainText("June");
  await page.getByRole("button",{name:"Close preview"}).click();
  await expect(rows.last()).toBeFocused();
  await rows.first().click();
  await folder.getByRole("button",{name:"Workspace"}).click();
  await expect(page.getByRole("region",{name:/Preview of/})).toHaveCount(0);
  await expect(rows).toHaveCount(2);
  await inbox.press("ArrowLeft");
  await expect(june).toHaveCount(0);
  await tree.getByRole("button",{name:"Projects"}).click();
  await expect(page.getByText(/What Dom builds/)).toBeVisible();
  await expect(page.getByRole("button",{name:/Upload|Delete/})).toHaveCount(0);
});

test("a delayed preview or folder cannot follow a switch to another area", async ({page}) => {
  await files(page);
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve});
  await page.route("**/api/files/preview?*", async route => { await held; await route.fallback(); });
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation",{name:"File explorer"});
  const response = page.waitForResponse("**/api/files/preview?*");
  await tree.getByText("rates.csv").click();
  await tree.getByText("Dom's files").click();
  await expect(page.getByText(/What Dom may read/)).toBeVisible();
  release();
  await response;
  await expect(page.getByRole("region",{name:/Preview of/})).toHaveCount(0);
  await expect(page.getByRole("button",{name:/Upload|Delete/})).toHaveCount(0);
});

test("switching locations clears the preview immediately without flashing placeholder rows", async ({page}) => {
  await files(page);
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation", {name:"File explorer"});
  await tree.getByText("rates.csv").click();
  await expect(page.locator("pre")).toContainText("rates.csv");
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/files/list?*", async route => { await held; await route.fallback(); });
  // Sample the browser's own loading animation at fixed offsets, independent
  // of how long Playwright or the server takes to answer.
  await page.evaluate(() => {
    const pane = document.querySelector(".explorer")!;
    const observer = new MutationObserver(() => {
      const rows = pane.querySelector("[data-skeleton]");
      if (!rows) return;
      observer.disconnect();
      const animation = rows.getAnimations()[0];
      const samples = [40, 120, 200, 400].map(ms => {
        if (animation) animation.currentTime = ms;
        return getComputedStyle(rows).opacity;
      });
      pane.setAttribute("data-samples", samples.join(","));
    });
    observer.observe(pane, {childList:true, subtree:true});
  });
  try {
    await tree.getByText("Dom's files").click();
    await expect(page.locator("pre")).toHaveCount(0);
    await expect(page.locator(".explorer")).toHaveAttribute("data-samples", "0,0,0,1");
    await expect(tree.getByText("rates.csv")).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByText(/What Dom may read/)).toBeVisible();
});

test("folder retry is visible and targets the failed folder", async ({page}) => {
  await files(page);
  await page.route("**/api/files/list?*path=inbox", route => route.fulfill({status:404,json:{detail:"Missing directory"}}), {times:1});
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation",{name:"File explorer"});
  await tree.getByText("inbox").click();
  await page.getByRole("button",{name:"Try again"}).click();
  await expect(tree.getByText("June")).toBeVisible();
});

test("short phone opens one pane and returns focus to the file", async ({page}) => {
  await page.setViewportSize({width:375,height:568});
  await page.emulateMedia({colorScheme:"dark",reducedMotion:"reduce"});
  await files(page);
  await page.goto("/app/work/files");
  await page.getByRole("button",{name:"inbox, folder"}).click();
  const file = page.getByRole("button",{name:"schedule.py",exact:true});
  await expect(file).toBeVisible();
  await capture(page,"phone");
  await file.click();
  await expect(page.locator("pre")).toContainText("inbox/schedule.py");
  await capture(page,"phone-file");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await page.getByRole("button",{name:"Back to folder"}).click();
  await expect(file).toBeFocused();
  await page.getByRole("button",{name:"Up one folder"}).click();
  await expect(page.getByRole("button",{name:"inbox, folder"})).toBeVisible();
  await page.getByLabel("File location").selectOption("home");
  await expect(page.getByText(/What Dom may read/)).toBeVisible();
});

test("project links fill in ancestor folders and preserve read-only access", async ({page}) => {
  await files(page);
  await page.route("**/api/files/list?area=projects*", async route => {
    const path = new URL(route.request().url()).searchParams.get("path")!;
    const entries = path === "" ? [entry("owner", "dir")] : path === "owner" ? [entry("tiles", "dir")] : [entry("tiles.py")];
    await route.fulfill({json:{
      area:"projects", writable:false, path, entries, truncated:false, mount_problem:null, full:false,
      project: path === "owner/tiles" ? {commits:[{sha:"abcde012345", subject:"Draw the tiles", at:""}]} : null,
    }});
  });
  await page.goto("/app/work/files?area=projects&path=owner/tiles");
  const tree = page.getByRole("navigation",{name:"File explorer"});
  await expect(tree.getByText("owner")).toBeVisible();
  await expect(page.getByRole("region",{name:"Recent commits"})).toContainText("Draw the tiles");
  await tree.getByText("tiles.py").click();
  await expect(page.locator("pre")).toContainText("owner/tiles/tiles.py");
  await expect(page.getByRole("button",{name:/Upload|Delete/})).toHaveCount(0);
});

test("a slow workspace folder cannot replace guest screenshots or expose workspace actions", async ({page}) => {
  await files(page);
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve});
  await page.route("**/api/files/list?*path=inbox", async route => {await held; await route.fallback();});
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation",{name:"File explorer"});
  const response = page.waitForResponse("**/api/files/list?*path=inbox");
  await tree.getByText("inbox").click();
  await tree.getByText("Guest desktop").click();
  release();
  await response;
  await expect(tree.getByRole("button",{name:"Guest desktop"})).toHaveAttribute("aria-current","true");
  await expect(tree.getByText("June")).toHaveCount(0);
  await expect(page.getByRole("button",{name:"Upload"})).toHaveCount(0);
});

test("uploads stay in the chosen directory and delete still requires confirmation", async ({page}) => {
  await files(page);
  const uploaded: string[] = [];
  const deleted: string[] = [];
  await page.route("**/api/files/upload", async route => {
    const {folder,name} = route.request().postDataJSON();
    uploaded.push(folder + "/" + name);
    await route.fulfill({json:{ok:true,message:"Uploaded."}});
  });
  await page.route("**/api/files/delete", async route => {
    deleted.push(route.request().postDataJSON().path);
    await route.fulfill({json:{ok:true,message:"Deleted."}});
  });
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation",{name:"File explorer"});
  await tree.getByText("inbox").click();
  await expect(tree.getByText("June")).toBeVisible();
  await page.locator('input[type="file"]').setInputFiles({name:"sample.txt", mimeType:"text/plain",buffer:Buffer.from("test")});
  await expect.poll(() => uploaded).toEqual(["inbox/sample.txt"]);
  await page.getByRole("button",{name:"Delete schedule.py"}).click();
  const dialog = page.getByRole("alertdialog");
  await dialog.getByRole("button",{name:"Keep it"}).click();
  expect(deleted).toEqual([]);
  await page.getByRole("button",{name:"Delete schedule.py"}).click();
  await dialog.getByRole("button",{name:"Delete",exact:true}).click();
  await expect.poll(() => deleted).toEqual(["inbox/schedule.py"]);
});

test("the phone tree switches files directly and keeps the nested path visible", async ({page}) => {
  await page.setViewportSize({width:375,height:568});
  await files(page);
  await page.goto("/app/work/files");
  const trigger = page.getByRole("button", {name:"Open file explorer"});
  const tree = page.getByRole("navigation", {name:"File explorer"});
  await trigger.click();
  await tree.getByRole("button", {name:"inbox"}).click();
  await tree.getByRole("button", {name:"June"}).click();
  const rows = tree.getByRole("button", {name:"schedule.py"});
  await expect(rows).toHaveCount(2);
  await rows.first().click();
  await expect(tree).toHaveCount(0);
  await expect(page.locator("pre")).toContainText("inbox/June/schedule.py");
  const trail = page.getByRole("navigation", {name:"Folder",exact:true});
  await expect(trail.getByRole("button")).toHaveText(["Workspace","inbox","June"]);
  await trigger.click();
  await expect(rows.first()).toHaveAttribute("aria-current", "true");
  await capture(page, "phone-tree");
  await tree.getByRole("button", {name:"rates.csv"}).click();
  await expect(page.locator("pre")).toContainText("rates.csv");
  await expect(trail.getByRole("button")).toHaveText(["Workspace"]);
  await trigger.click();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(page.locator("pre")).toContainText("rates.csv");
});

test("Markdown opens formatted with access to the original source", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 720 });
  await files(page);
  await page.goto("/app/work/files");
  const tree = page.getByRole("navigation", {name:"File explorer"});
  const file = tree.getByRole("button", {name:"project-notes.md"});
  await file.click();
  const heading = page.locator(".markdown").getByRole("heading", {name:"project-notes.md"});
  await expect(heading).toBeVisible();
  await page.getByRole("button", {name:"Source", exact:true}).click();
  await expect(page.locator("pre")).toContainText("# project-notes.md");
  await page.getByRole("button", {name:"Preview", exact:true}).click();
  await expect(heading).toBeVisible();
  await page.getByRole("button", {name:"Source", exact:true}).click();
  await tree.getByRole("button", {name:"rates.csv"}).click();
  await expect(page.getByRole("button", {name:"Wrap"})).toBeVisible();
  await file.click();
  await expect(heading).toBeVisible();
});
