import type { Page } from "@playwright/test";
import { expect, test } from "./fetching";
import type { Permissions } from "../src/lib/api";

// The three between-chats controls. Every save is answered here, so the shared preview server is never written to.

const CONTROLS = [
  {
    name: "Pings", id: "between-chats-pings-label", path: "/api/permissions/between-chats",
    key: "pings", field: "between_chats_pings", toast: "Pings between chats",
    detail: "Dom tells you in his words, knows he did, and passes your answer back.",
  },
  {
    name: "Follow-ups", id: "between-chats-follow-ups-label", path: "/api/permissions/between-chats/follow-ups",
    key: "follow_ups", field: "between_chats_follow_ups", toast: "Follow-ups",
    detail: "Dom checks back in the chat where it was said: in a reply when he is already talking there, or at a quiet moment.",
  },
  {
    name: "Passing news on", id: "between-chats-pass-on-label", path: "/api/permissions/between-chats/pass-on",
    key: "pass_on", field: "between_chats_pass_on", toast: "Passing news on",
    detail: "Dom drafts news from a group in his own words and asks you on a card, at most two a day. Nothing goes until you approve it, and who may hear it is checked again at the send.",
  },
] as const;

const trigger = (page: Page, id: string) => page.locator(`[aria-labelledby="${id}"]`);

async function choose(page: Page, id: string, option: string) {
  await trigger(page, id).click();
  await page.getByRole("option", { name: option, exact: true }).click();
}

/** Open the card with all three off. Saves are recorded, and answered with the next revision (or `status`). */
async function open(page: Page, look: string) {
  await page.addInitScript((value) => localStorage.setItem("dom-look", value), look);
  const state = {
    data: null as Permissions | null,
    writes: [] as { path: string; body: unknown }[],
    status: 200,
    hold: null as Promise<void> | null,
  };
  await page.route("**/api/permissions", async (route) => {
    state.data ??= {
      ...((await (await route.fetch()).json()) as Permissions),
      between_chats_pings: "off", between_chats_follow_ups: "off", between_chats_pass_on: "off",
    };
    await route.fulfill({ json: state.data });
  });
  await page.route("**/api/permissions/between-chats{,/**}", async (route) => {
    const path = new URL(route.request().url()).pathname;
    const body = route.request().postDataJSON();
    state.writes.push({ path, body });
    await state.hold;
    if (state.status !== 200) {
      await route.fulfill({ status: state.status, json: { detail: "Refused for the test" } });
      return;
    }
    const control = CONTROLS.find((item) => item.path === path)!;
    state.data = { ...state.data!, revision: `saved-${state.writes.length}`, [control.field]: body[control.key] };
    await route.fulfill({ json: state.data });
  });
  await page.goto("/app/system?section=permissions");
  await expect(trigger(page, CONTROLS[0].id)).toBeVisible();
  return state;
}

for (const look of ["new", "classic"]) {
  test.describe(`between-chats controls (${look})`, () => {
    test("each saves to its own path and body, carrying the revision on", async ({ page }) => {
      const state = await open(page, look);
      let revision = state.data!.revision;
      for (const [index, control] of CONTROLS.entries()) {
        await expect(trigger(page, control.id)).toHaveAccessibleName(control.name);
        await expect(trigger(page, control.id)).toHaveText("Off");
        await choose(page, control.id, "On");
        await expect(page.getByText(`${control.toast}: on.`, { exact: true })).toBeVisible();
        await expect(trigger(page, control.id)).toHaveText("On");
        await expect(page.getByText(control.detail, { exact: true })).toBeVisible();
        expect(state.writes[index]).toEqual({ path: control.path, body: { revision, [control.key]: "on" } });
        revision = `saved-${index + 1}`;
      }
      // Each reads the value as it now stands, and carries the revision the others left.
      for (const [index, control] of CONTROLS.entries()) {
        await choose(page, control.id, "Shadow");
        await expect(page.getByText(`${control.toast}: shadow.`, { exact: true })).toBeVisible();
        expect(state.writes[3 + index]).toEqual({ path: control.path, body: { revision, [control.key]: "shadow" } });
        revision = `saved-${4 + index}`;
      }
      await choose(page, CONTROLS[0].id, "Shadow"); // already the value: nothing is sent
      await expect(trigger(page, CONTROLS[0].id)).toHaveAttribute("aria-expanded", "false");
      expect(state.writes).toHaveLength(6);
    });

    test("one save locks all three, with Saving on the Pings row", async ({ page }) => {
      const state = await open(page, look);
      for (const control of CONTROLS) {
        let release!: () => void;
        state.hold = new Promise<void>((resolve) => (release = resolve));
        const before = await trigger(page, control.id).innerText();
        await choose(page, control.id, before === "On" ? "Off" : "On");
        for (const other of CONTROLS) await expect(trigger(page, other.id)).toBeDisabled();
        const status = page.getByRole("status").filter({ hasText: "Saving…" });
        await expect(status).toHaveCount(1);
        await expect(page.locator(`div:has(> #${CONTROLS[0].id})`).getByRole("status")).toHaveText("Saving…");
        release();
        for (const other of CONTROLS) await expect(trigger(page, other.id)).toBeEnabled();
        await expect(status).toHaveCount(0);
      }
    });

    test("a refused save keeps the value and revision, and unlocks", async ({ page }) => {
      const state = await open(page, look);
      const revision = state.data!.revision;
      state.status = 409;
      for (const [index, control] of CONTROLS.entries()) {
        const refused = page.waitForResponse((response) => new URL(response.url()).pathname === control.path);
        await choose(page, control.id, "On");
        await refused;
        await expect(trigger(page, control.id)).toBeEnabled();
        await expect(trigger(page, control.id)).toHaveText("Off");
        await expect(page.getByText(`${control.toast}: on.`, { exact: true })).toHaveCount(0);
        expect(state.writes[index]).toEqual({ path: control.path, body: { revision, [control.key]: "on" } });
      }
      await expect(page.getByText("Refused for the test").first()).toBeVisible();
    });
  });
}
