import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

/** A WCAG AA scan of the page, or of `include` within it, with violations spelled out in the failure. */
export async function axe(page: Page, include?: string) {
  const builder = new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]);
  const result = await (include ? builder.include(include) : builder).analyze();
  expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}
