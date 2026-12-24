import AxeBuilder from "@axe-core/playwright";
import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";

// A blank page, small. DOM_PAGES_DIR swaps real drawn pages in, to look at them.
const BLANK = Buffer.from("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAFA3PEY8MlBGQUZaVVBfeMiCeG5uePWvuZHI////////////////////////////////////////////////////wAALCAARAAwBAREA/8QAFQABAQAAAAAAAAAAAAAAAAAAAAT/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAA/ALQAf//Z", "base64");
const shown = (number: string) =>
  process.env.DOM_PAGES_DIR ? readFileSync(`${process.env.DOM_PAGES_DIR}/docx-${number}.jpg`) : BLANK;

async function files(page: Page, look: "new" | "classic") {
  await page.addInitScript(look => localStorage.setItem("dom-look", look), look);
  await page.route("**/api/files/list?*", route => route.fulfill({ json: {
    area: "workspace", path: "", writable: true, truncated: false, mount_problem: null, full: false, project: null,
    entries: [{ name: "minutes.docx", kind: "file", size: 4200, modified: "2026-12-01T01:02Z" }],
  } }));
  await page.route("**/api/files/preview?*", route => route.fulfill({ json: {
    kind: "none", name: "minutes.docx", size: 4200, modified: "2026-12-01T01:02Z",
  } }));
  let asked = 0;
  await page.route("**/api/files/pages?*", route => route.fulfill({ json: asked++
    ? { state: "ready", key: "a".repeat(64), pages: 2, more: true }
    : { state: "working", message: "Making pictures of the pages…" } }));
  await page.route("**/api/files/pages/*", route => route.fulfill({
    contentType: "image/jpeg", body: shown(new URL(route.request().url()).pathname.split("/").at(-1)!),
  }));
  await page.goto("/app/work/files");
}

for (const [look, width, scheme] of [["new", 1280, "light"], ["new", 390, "dark"], ["classic", 1280, "dark"]] as const) {
  test(`a document shows its pages (${look}, ${width}px, ${scheme})`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width, height: 800 });
    await files(page, look);
    await page.getByRole("list", { name: "Files and folders" }).getByRole("button", { name: "minutes.docx", exact: true }).click();
    await expect(page.getByText("Making pictures of the pages…")).toBeVisible();
    const first = page.getByRole("img", { name: "Page 1 of 2" });
    await expect(first).toBeVisible();
    await expect(page.getByText("Only the first 2 pages are shown.")).toBeVisible();
    const fit = (await first.boundingBox())!.width;
    expect(fit).toBeLessThanOrEqual(width);
    if (process.env.DOM_SHOTS_DIR) await page.screenshot({ path: `${process.env.DOM_SHOTS_DIR}/${look}-${width}.png` });
    await page.getByRole("button", { name: "Zoom in" }).press("Enter");
    await expect.poll(async () => (await first.boundingBox())!.width).toBeGreaterThan(fit * 1.2);
    const found = await new AxeBuilder({ page }).include("[aria-label='Pages of minutes.docx']").analyze();
    expect(found.violations).toEqual([]);
  });
}
