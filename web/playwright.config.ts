import { defineConfig } from "@playwright/test";

import { LAYERED_PORT, PREVIEW_PORT as PORT, PREVIEW_TOKEN as TOKEN } from "./screens/preview";

// Screens run against tests/web_preview.py: the real dashboard app (auth, CSP) with a fictional Dom.

export default defineConfig({
  testDir: "./screens",
  snapshotPathTemplate: "{testDir}/baseline/{arg}{ext}",
  workers: 1,
  // One test at a time against one server, but CI's parts (--shard) split the run test by test, not file by file.
  fullyParallel: true,
  reporter: [["list"]],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    extraHTTPHeaders: { Authorization: "Bearer " + TOKEN },
    browserName: "chromium",
    // The strip lists group by the viewer's own day: one time zone everywhere keeps the groups in every baseline.
    timezoneId: "UTC",
  },
  expect: { toHaveScreenshot: { animations: "disabled", caret: "hide", maxDiffPixelRatio: 0.01 } },
  webServer: [
    {
      command: `uv run python tests/web_preview.py --port ${PORT}`,
      cwd: "..",
      url: `http://127.0.0.1:${PORT}/app`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
    {
      // Layered memory's pages (screens/memory.spec.ts): the same Dom, his notes moved to pages.
      command: `uv run python tests/web_preview.py --port ${LAYERED_PORT} --layered`,
      cwd: "..",
      url: `http://127.0.0.1:${LAYERED_PORT}/app`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
  ],
});
