import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
import type { Permissions } from "../src/lib/api";

const permissions = "/app/system?section=permissions";
const group = "Start conversations in groups";
const change = (page: Page) => page.getByRole("button", { name: "Change " + group });
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("dom-look", "new"));
});

test("flag off, denied binary save leaves the saved level alone", async ({ page }) => {
  let request;
  await page.route("**/api/permissions", async route => {
    if (route.request().method() === "GET") return route.continue();
    request = route.request().postDataJSON();
    await route.fulfill({ status: 403, json: { detail: "Denied" } });
  });
  await page.goto(permissions);
  await change(page).click();
  await expect(page.getByRole("radiogroup", { name: group }).getByRole("radio")).toHaveCount(2);
  await expect(page.getByRole("radio", { name: "Ask first" })).toHaveCount(0);
  const before = await change(page).innerText();
  const enabled = before.includes("Off");
  await page.getByRole("radiogroup", { name: group }).getByRole("radio", { name: enabled ? "Allow" : "Off", exact: true }).press("Space");
  await page.getByRole("button", { name: "Save permission" }).click();
  await expect(page.getByText("Permission unchanged.")).toBeVisible();
  await expect(change(page)).toHaveText(before);
  expect(request).toEqual({ revision: expect.any(String), id: "openers_groups", enabled });
});

test("only offered levels can be saved and a stale action needs review", async ({ page }) => {
  let data!: Permissions;
  const writes: unknown[] = [];
  await page.route("**/api/permissions", async route => {
    data = await (await route.fetch()).json();
    const opener = data.items.find(i => i.id === "openers_groups")!;
    opener.levels = ["off", "ask", "allow"];
    await route.fulfill({ json: data });
  });
  await page.route("**/api/permissions/level", async route => {
    writes.push(route.request().postDataJSON());
    data.items.find(i => i.id === "openers_groups")!.level = "ask";
    if (writes.length === 1) await route.fulfill({ json: data });
    else await route.fulfill({ status: 409, json: { detail: "Changed" } });
  });
  await page.goto(permissions);
  await change(page).click();
  await page.getByRole("radio", { name: "Ask first" }).press("Space");
  const save = page.getByRole("button", { name: "Save permission" });
  await save.click();
  await expect(change(page)).toHaveText(/Ask first/);
  expect(writes[0]).toEqual({ kind: "setting", revision: data.revision, id: "openers_groups", level: "ask" });
  const action = data.actions.find(a => !a.levels.includes("allow"))!;
  await page.getByRole("button", { name: "Change " + action.label, exact: true }).click();
  await expect(page.getByRole("radio", { name: "Allow" })).toHaveCount(0);
  const level = action.level === "ask" ? "off" : "ask";
  await page.getByRole("radiogroup", { name: action.label }).getByRole("radio", { name: level === "off" ? "Off" : "Ask first" }).press("Space");
  await save.click();
  await expect(page.getByText(/Review the latest permissions/)).toBeVisible();
  expect(writes[1]).toEqual({ kind: "action", revision: action.level_revision, id: action.id, level });
});

test("memory and relay have distinct policies and leak screening still needs confirmation", async ({ page }) => {
  let data!: Permissions;
  const writes: unknown[] = [];
  await page.route("**/api/permissions", async route => {
    if (route.request().method() === "GET") {
      data = await (await route.fetch()).json();
      const leak = data.items.find(item => item.id === "leak_check")!;
      leak.enabled = true;
      leak.level = "allow";
      await route.fulfill({ json: data });
    } else {
      writes.push(route.request().postDataJSON());
      await route.fulfill({ status: 409, json: { detail: "Configuration changed" } });
    }
  });
  await page.goto(permissions);
  await expect(change(page)).toBeVisible();
  for (const [id, labels] of [
    ["memory_self_edit", ["Off", "Approval"]],
    ["cross_chat_auto_send", ["Approval", "Undo window"]],
    ["owner_group_mail", ["Off", "Preview", "When asked"]],
    ["leak_check", ["Off", "Allow"]],
  ] as const) {
    const label = data.items.find(item => item.id === id)!.label;
    await page.getByRole("button", { name: "Change " + label, exact: true }).click();
    const options = page.getByRole("radiogroup", { name: label, exact: true });
    await expect(options.locator("label")).toHaveText([...labels]);
  }
  await page.locator('input[name="permission-leak_check"][value="off"]').press("Space");
  await page.getByRole("button", { name: "Save permission" }).click();
  await expect(page.getByRole("alertdialog")).toBeVisible();
  expect(writes).toHaveLength(0);
  await page.getByRole("button", { name: "Turn off", exact: true }).click();
  await expect(page.getByText(/Review the latest permissions/)).toBeVisible();
  expect(writes).toEqual([{ revision: data.revision, id: "leak_check", enabled: false }]);
});

test("short phone keeps the permission editor and long labels inside the panel", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 568 });
  await page.goto(permissions);
  await change(page).click();
  await expect(page.getByRole("radiogroup", { name: group })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
  const cancel = page.getByRole("button", { name: "Cancel", exact: true }).first();
  await cancel.click();
  await expect(change(page)).toHaveAttribute("aria-expanded", "false");
});

for (const scenario of ["new editor", "already open", "concurrent edit"]) {
  test(`Reply Controls advances only newly opened permission editors (${scenario})`, async ({ page }) => {
    await page.goto(permissions);
    await expect(change(page)).toBeVisible();
    const alreadyOpen = scenario === "already open";
    const conflict = scenario !== "new editor";
    const headers = { Origin: new URL(page.url()).origin };
    if (alreadyOpen) await change(page).click();
    const confidence = page.getByLabel("Jev confidence", { exact: true });
    const before = Number(await confidence.inputValue());
    await confidence.fill(before === 0.7 ? "0.8" : "0.7");
    const reply = page.waitForResponse("**/api/permissions/reply-controls");
    await page.getByRole("button", { name: "Save triage and bot loops" }).click();
    const saved = await reply;
    expect(saved.status()).toBe(200);
    const updated = await saved.json();
    const original = saved.request().postDataJSON().revision;
    expect(updated.revision).not.toBe(original);
    await expect(page.getByText("Reply and bot-loop settings saved.")).toBeVisible();
    if (!alreadyOpen) await change(page).click();
    async function restoreControls(revision: string) {
      const response = await page.request.post("/api/permissions/reply-controls", {
        headers, data: { ...saved.request().postDataJSON(), revision, triage_confidence: before },
      });
      expect(response.status()).toBe(200);
    }
    // Simulate another tab changing the file after the editor opens.
    if (scenario === "concurrent edit") await restoreControls(updated.revision);
    const enabled = (await change(page).innerText()).includes("Off");
    await page.getByRole("radiogroup", { name: group }).getByRole("radio", { name: enabled ? "Allow" : "Off", exact: true }).press("Space");
    const answer = page.waitForResponse(response => response.url().endsWith("/api/permissions") && response.request().method() === "POST");
    await page.getByRole("button", { name: "Save permission" }).click();
    const result = await answer;
    expect(result.status()).toBe(conflict ? 409 : 200);
    expect(result.request().postDataJSON().revision).toBe(alreadyOpen ? original : updated.revision);
    if (conflict) await expect(page.getByText(/Review the latest permissions/)).toBeVisible();
    if (!conflict) {
      const restored = await page.request.post("/api/permissions", {
        headers, data: { revision: (await result.json()).revision, id: "openers_groups", enabled: !enabled },
      });
      expect(restored.status()).toBe(200);
      await restoreControls((await restored.json()).revision);
    } else if (alreadyOpen) await restoreControls(updated.revision);
  });
}
