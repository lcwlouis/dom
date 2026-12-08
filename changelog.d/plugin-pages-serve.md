- **Plugin pages, for you, on an apps origin of their own (off by default).** New `[plugins.pages]` settings
  (`enabled`, `bind`, `port`, `origin`) serve approved plugins' pages on a separate listener, meant for a public
  hostname that isn't the dashboard's and has no Access login. It won't start on the dashboard's hostname or port, and
  it has three routes and nothing of the dashboard's: a single-use ticket that opens the shell, a single-use frame, and
  the page's calls. A call takes the same path as Dom's own plugin calls (scope, 4 KB of arguments, private notes, the
  leak check, the approved bytes), at most 30 a minute per session, authenticated by a session header (never a cookie)
  and only from the shell's own origin. A busy plugin is tried again by the shell. The Plugins page has an **Open
  page** button for an approved plugin whose page is offered in your DM; its link is single-use and lasts 10 minutes. A page can't open a nested frame (which would bring its own WebRTC): the page's
  bridge removes any frame, object or embed as it is added, and page files that name one are refused. Dom warns when
  `web.public_url` is unset, since the hostname check can't run without it.
