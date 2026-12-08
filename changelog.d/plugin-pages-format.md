### Plugin pages: the format and the page check (nothing is served yet)

- A plugin can declare a page: a `[page]` table (entry, title, scopes, and `send` and `uploads` for later), plus up to 5 files in `page/` (HTML, CSS, JS, SVG; 256 KB). Page files are reviewed and hashed with the code. The code limit stays at 10 files and 64 KB. A network or storage plugin's page is offered in your DM only.
- A build that makes a page gets a page check after its plugin check. The check runs in a check container with no network: Dom's shell and the page's sandboxed frame are opened in a headless browser at 390 and 1280 px wide.
  - The page's calls come back to Dom. Dom runs the plugin's own tool offline, in the plugin sandbox, with empty storage.
  - The build isn't done if there's a console error, a blocked or outside request, or a serious axe-core 4.14.1 finding.
  - The receipt says where the page shows and what the check found.
- The frame: an opaque-origin `sandbox="allow-scripts"` iframe with a no-network policy. Its only way out is `dom.call`. The shell's `frame-src` stops it navigating away, and peer connections are refused.
- The review page shows the page's scopes and the check's screenshots next to its files.
