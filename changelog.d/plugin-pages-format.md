- **Plugins can have a page, checked in a browser before you see the card (nothing is served yet).** A plugin can
  declare a `[page]` table (entry, title, scopes, and `send` and `uploads` for later) and up to 5 files in `page/`
  (HTML, CSS, JS, SVG; 256 KB), reviewed and hashed with the code; the code limit stays 10 files and 64 KB. A network
  or storage plugin's page is offered in your DM only. A build that makes a page gets a page check after its plugin
  check: in a check container with no network, Dom's shell and the page's sandboxed frame open in a headless browser
  at 390 and 1280 px. The page's calls come back to Dom, which runs the plugin's own tool offline with empty storage.
  The build isn't done on a console error, a blocked or outside request, a page that stops answering, or a serious
  axe-core 4.14.1 finding, and the receipt says where the page shows and what the check found. The frame is an
  opaque-origin `sandbox="allow-scripts"` iframe with a no-network policy whose only way out is `dom.call`; the shell's
  `frame-src` stops it navigating away, and peer connections are refused. The review page shows the page's scopes and
  the check's screenshots next to its files.
