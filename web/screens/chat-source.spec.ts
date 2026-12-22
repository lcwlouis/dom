import { expect, test, type Page } from "@playwright/test";

async function backlog(page: Page, side: boolean) {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
  const reads: string[] = [];
  const sent: unknown[] = [];
  let latest = 241;
  let fail = false;
  let release: (() => void) | undefined;
  await page.route("**/api/talk?*", async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.has("thread") !== side) return route.fallback();
    const source = Number(url.searchParams.get("message"));
    const after = url.searchParams.get("after");
    const before = url.searchParams.get("before");
    const end = before ? Number(before) - 1 : latest;
    const start = source || (after !== null ? Number(after) + 1 : Math.max(1, end - 39));
    reads.push(url.search);
    if (fail && !source && after === null) return route.fulfill({ status: 503, json: {} });
    const messages = Array.from({ length: Math.min(after === null ? 40 : 100, Math.max(0, end - start + 1)) }, (_, i) => {
      const id = start + i;
      return { id, msg_id: id, mine: false, who: "Alex", text: "Message " + id,
        at: new Date(Date.UTC(2026, 11, 5, 10, id)).toISOString(), origin: "web", edited: false, media: null };
    });
    if (after !== null && Number(after) === 80) await new Promise<void>(resolve => { release = resolve; });
    await route.fulfill({ json: {
      chat_id: 1, full: true, messages, has_more: start > 1, typing: false, traced: true,
      ...(side ? { thread: { id: -1, title: "Past plan", anchor: null, messages: latest, kind: "replies" } } : { side_threads: [] }),
    } });
  });
  await page.route("**/api/talk/send", route => {
    sent.push(route.request().postDataJSON());
    latest++;
    return route.fulfill({ json: {} });
  });
  await page.goto("/app?" + (side ? "thread=-1&" : "") + "message=41");
  await expect(page.locator('[data-message="41"]')).toBeInViewport();
  return { reads, sent, setFailure(value: boolean) { fail = value; }, held: () => !!release, release: () => release?.() };
}

test("jump to latest keeps the source until the current page arrives, then ignores an earlier poll", async ({ page }) => {
  const data = await backlog(page, false);
  try {
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect.poll(data.held).toBe(true);
    const jump = page.getByRole("button", { name: "Jump to latest" });
    await expect(jump).toBeVisible({timeout: 1500});
    data.setFailure(true);
    await jump.click();
    await expect(page.getByText(/Couldn’t load the latest messages/)).toBeVisible();
    await expect(page.locator('[data-message="41"]')).toBeVisible();
    data.setFailure(false);
    await jump.click();
    await expect(page.locator('[data-message="241"]')).toBeInViewport();
    await expect(jump).toHaveCount(0);
    expect(new URL(page.url()).searchParams.has("message")).toBe(false);
    const delivered = page.waitForResponse(r => r.url().includes("after=80"));
    data.release();
    await (await delivered).finished();
    await expect(page.locator('[data-message="81"]')).toHaveCount(0);
    await page.getByRole("button", { name: "Load earlier messages" }).click();
    await expect(page.locator('[data-message="201"]')).toBeVisible();
  } finally { data.release(); }
});

for (const side of [false, true]) {
  test("sending from an old " + (side ? "side thread" : "DM") + " shows the new message in one read", async ({ page }) => {
    await page.setViewportSize({width: 390, height: 844});
    const data = await backlog(page, side);
    const draft = page.locator(side ? "#side-draft" : "#talk-draft");
    try {
      await draft.fill("Please change Sunday");
      await draft.press("Enter");
      await expect.poll(() => data.sent.length).toBe(1);
      await expect(page.locator('[data-message="242"]')).toBeInViewport({timeout: 2000});
      expect(data.reads).toHaveLength(2);
      const query = new URLSearchParams(data.reads[1]);
      expect(query.has("after") || query.has("message")).toBe(false);
      expect(query.get("thread")).toBe(side ? "-1" : null);
      expect(new URL(page.url()).searchParams.get("thread")).toBe(side ? "-1" : null);
      await expect(draft).toHaveValue("");
    } finally { data.release(); }
  });
}
