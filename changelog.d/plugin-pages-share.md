- **Plugin pages can be shared into a chat, and open inside Telegram (off until you set up the Mini App).** With
  `[plugins.pages] mini_app` set to your BotFather Mini App's link, Dom has a `share_plugin_page` tool: in a chat where
  an approved plugin offers its page, he posts a button that opens it as a Telegram Mini App, for 7 days, at most 5
  live shares a chat. Opening checks Telegram's signed sign-in for this bot (at most 10 minutes old), that the share is
  live, the plugin approved and its page offered in that chat, the chat approved and the viewer in it (the friend or
  you in a DM; a group member, asked of Telegram every 10 minutes). A link forwarded to another chat opens nothing. A
  page knows a viewer only by an id that differs per plugin and chat. An open page stops working once its share is
  stopped, its chat isn't approved or its viewer has left. Calls are held to 30 a minute per viewer and 120 per chat,
  opens to 10 a minute per person and 20 per share, and each Telegram sign-in opens once. Sharing a page again in the
  same chat gives the same button another week. The Plugins page lists shared pages with **Stop sharing**; retiring,
  rejecting or deleting a plugin stops its shares for good. Sending files from a page and friends' uploads come next.
