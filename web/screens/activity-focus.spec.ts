import { expect, test, type Locator } from "@playwright/test";

async function visibleControl(control: Locator) {
  await expect(control).toBeFocused();
  await expect(control).toBeInViewport({ ratio: 0.98 });
  // A sticky table heading can cover a control even though it is in the viewport.
  await expect.poll(() => control.evaluate(el => {
    const box = el.getBoundingClientRect();
    return [box.left + 5, box.right - 5].every(x =>
      el.contains(document.elementFromPoint(x, box.top + box.height / 2))
    );
  })).toBe(true);
}

for (const width of [320, 375, 768]) {
  test(`Activities keeps focused room controls clear of the pinned column at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 720 });
    await page.goto("/app/memory/activities");
    const matrix = page.getByRole("region", { name: "What each chat hears, by kind of activity" });
    await matrix.focus();
    const menus = matrix.getByRole("button", { name: /Actions for .*levels/ });
    for (const menu of [menus.first(), menus.last()]) {
      await page.keyboard.press("Tab");
      await visibleControl(menu);
    }
    await page.keyboard.press("Shift+Tab");
    await visibleControl(menus.first());
    const fields = matrix.getByRole("combobox");
    for (let i = 0; i < 4; i++) {
      await fields.nth(i).focus();
      await visibleControl(fields.nth(i));
    }
  });
}
