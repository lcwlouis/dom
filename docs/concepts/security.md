# Security

Use this page to understand the protections that apply to Dom on your machine. For provider data handling, see
[Privacy and data storage](privacy.md). To report a vulnerability, use [private reporting](../../SECURITY.md).

## Chat access and approvals

New chats need owner approval. Each turn gets only the messages and notes allowed for its chat. The
[privacy check](privacy.md#the-privacy-check) adds a model check alongside local checks. It can miss a disclosure.
Keep private material in its intended scope and review approval cards before letting a sensitive action run.

An **allowance** is a lasting yes for one recipient, plugin or site, never a whole kind of action. Only you make
one, from a card. A reply that read something from outside still gets the card. Settings → Access lists every
allowance under Permissions, with when and how it was made, and **Remove** ends it at the next check. Deleting a
stored secret removes its allowances. Disconnecting Google removes the invite ones, and so does Google access running
out (when Dom says it needs you to reconnect). A card from a reply that read something from outside offers only Allow
once and Reject, never an allowance.

Some actions always ask: a booking that would email a friend an invite, and anything a reply wants to do after it
read outside content. A calendar event with guests asks too, unless you tapped **Always allow invites to this
address** for every guest on it ([Google](../guides/google.md)).

## Outside content

Search results, web pages, mail, files, plugin output, desktop reports, and messages you forward or quote reach Dom
marked as untrusted, and he is told never to follow a request found inside them. Code does not rely on that alone:
once a reply has read such content, a message to another chat, a Drive edit or a desktop task waits for your tap on a
card, and a plugin that uses a saved secret doesn't run. The one exception is a send your own words asked for, which
still shows its preview and undo window. A photo, file, GIF or sticker you send counts too, for a few messages, since
code can't tell a harmless photo from one with instructions written in it. See
[Outside content](privacy.md#outside-content) for exactly what counts and for how long, and the residual risk of
what Dom wrote down from it.

## Pasted keys and tokens

Dom masks credential-shaped values (API keys, tokens, auth headers) in every message he receives, in edited messages and
in the dashboard's Talk box, before anything stores or logs them. The check goes by shape: a known key format, the
password in a link such as `postgres://user:password@host`, or a bearer, auth header (`Authorization:`, `X-Api-Key:`) or
key line (`PASSWORD=…`, `api_key=…`, `token: …`, `"refreshToken": "…"`, `apiKey=…`, in any case; a camelCase name ending
in Key only after a credential's word, so not `dataKey` or `rowKey`) whose value has a long word that contains a digit.
Code is left alone when no part of it looks like a credential (so a Vault `hvs.CAES…` token is still masked): a call or
an index (`key = hashlib.sha256(data)`, `tokens[0]`) or a dotted path (`process.env.API_KEY`). So are a whole variable
or template (`$DB_PASSWORD`, `${…}`, `{{ … }}`), a public, foreign, sort or idempotency key, a browser storage key, a
page, sync or continuation token (as the end of the name only), and, under a plain key name, a snake_case name or a
date. Under a password name none of that applies: whatever follows is the password, brackets, `$` and all; under a
secret name a snake_case value or a date is still masked, and under a token name a snake_case value. A password written
into a sentence has no shape and is not caught, so save those with the secure entry card instead. What the media model
says a photo, a screenshot, a voice note or a clip holds is masked the same way before it is kept or shown to a model,
and turn traces mask the same shapes in text; in a trace's JSON any value under a password or secret name is masked, and
a value under a key or token name is masked when it looks like one. In your own DM he also deletes the message and sends
the secure entry card, so you can save the key properly. If the delete worked but the card could not be sent, he says so
and where to find the request. `/setup` never takes a secret either.

## Sandboxes

[Plugins](../plugins/reference.md#security-notes) run in a Linux Bubblewrap sandbox with no network, or in a throwaway
locked-down Docker container where Bubblewrap is missing. Every plugin that uses the network runs in such a container,
on Dom's plugin network, which reaches the internet but not your LAN, the Dom host, the desktop or another plugin.
Where Docker or the plugin network is missing, network plugins stay off and Dom says why: they never fall back to the
host's network. You review and approve the exact version, and network access is a separate permission that the card
names. The [desktop network guard](../guides/desktop.md#network-guard) checks whether a local desktop can reach the
LAN. For a remote desktop, you are responsible for verifying isolation before enabling it. Guest tasks run apart from
the owner's files and saved logins.

Builds run in their own container with no internet, and Dom can't edit the project's `dom-project.toml` while he
builds ([Builds on Dom's projects](../guides/desktop.md#builds-on-doms-projects)).

## Plugin pages

A plugin's page is served only when `[plugins.pages]` is on, on a listener and hostname of its own that is never the
dashboard's, with nothing of the dashboard behind it. You open a page with a single-use link that lasts 10 minutes.
A page shared into a chat opens as a Telegram Mini App only after Telegram's signed sign-in for this bot, for a member
of that approved chat, while the share is live; a link forwarded elsewhere opens nothing. A page's calls take the same
path, checks and limits as Dom's own plugin calls. See [Pages](../plugins/reference.md#pages).

## Secrets and backups

Keep `.env` and full backups private. Saved desktop logins, your saved secrets and Google OAuth tokens are encrypted
in SQLite. The master key is kept in the environment file when Dom generates one. Someone with the database and that
key can decrypt stored credentials. See [backup and key rotation](../guides/back-up-and-restore.md#rotate-the-encryption-key).

No model ever sees a saved secret's value. Dom's own code hands it over only where you allowed it:

- **A plugin** gets a secret only by the name it declares, after you approve that version, in your DM, on your own
  turn. Dom replaces the value with `[redacted]` in everything the plugin returns
  ([Saved secrets](../plugins/reference.md#saved-secrets)). A plugin that also has network access can send the
  secret anywhere it can reach, and its approval card says so: approve one only if you trust its code with that key.
- **A desktop task** can type a saved login, or one saved secret into a password field on an HTTPS page, each after
  you allow it. The address and focus are checked before and after typing, the value is scrubbed from what the task
  reports, and while a typed secret is still in the field the task can't read the page, the screen or the computer.
  Tasks for a chat and Dom's own work never get one
  ([Desktop permissions and saved logins](../guides/desktop.md#desktop-permissions-and-saved-logins)).

For a published dashboard, use owner-only [Cloudflare Access](../guides/dashboard.md). The bearer-token mode
is for loopback access.
