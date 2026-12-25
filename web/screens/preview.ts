import type { Page } from "@playwright/test";

// tests/web_preview.py: a fictional Dom on the real dashboard app, for the screens and `npm run dev`.
// The token is a fixed local test value, accepted only by that preview server.
// DOM_PREVIEW_PORT picks another port, so screens in two worktrees don't reuse each other's server.
export const PREVIEW_PORT = Number(process.env.DOM_PREVIEW_PORT ?? 8765);
export const PREVIEW_TOKEN = "preview-token-" + "p".repeat(32);
// The same fictional Dom with layered memory on (tests/web_preview.py --layered), for screens/memory.spec.ts.
export const LAYERED_PORT = Number(process.env.DOM_PREVIEW_LAYERED_PORT ?? PREVIEW_PORT + 1);

/** Collect every CSP violation and every request that leaves Dom's origin. */
export async function watch(page: Page) {
  const problems: string[] = [];
  page.on("console", (message) => {
    if (/Content Security Policy|Refused to/i.test(message.text())) problems.push(message.text());
  });
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.host !== `127.0.0.1:${PREVIEW_PORT}`) problems.push(`external request: ${url.origin}`);
  });
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      console.error(`Refused to: ${event.violatedDirective} ${event.blockedURI}`);
    });
  });
  return problems;
}
