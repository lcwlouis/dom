### Plugin pages: served on an apps origin of their own, for you (off by default)

- New `[plugins.pages]` settings (`enabled`, `bind`, `port`, `origin`) serve approved plugins' pages on a separate listener. It's meant for a public hostname that isn't the dashboard's and has no Access login. It's off by default, and it won't start on the dashboard's hostname or port.
- That listener has three routes and nothing of the dashboard's:
  - a single-use ticket that opens the shell;
  - a single-use frame;
  - the page's calls.
- A call takes the same path as Dom's own plugin calls (scope, 4 KB of arguments, private notes, the leak check, the approved bytes), with at most 30 calls a minute per session. It's authenticated by a session header, never a cookie, and only from the shell's own origin.
- The Plugins page has an **Open page** button for an approved plugin whose page is offered in your DM. It opens a single-use link that lasts 10 minutes.
