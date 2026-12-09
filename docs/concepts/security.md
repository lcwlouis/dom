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

## Sandboxes

[Plugins](../plugins/reference.md#security-notes) run in a Linux Bubblewrap sandbox with no network, or in a throwaway locked-down Docker container where Bubblewrap is missing and for every network plugin, whose container reaches the internet but not your LAN. You review and approve
the exact version, and network access is a separate permission. The [desktop network guard](../guides/desktop.md#network-guard)
checks whether a local desktop can reach the LAN. For a remote desktop, you are responsible for verifying
isolation before enabling it. Guest tasks run apart from the owner's files and saved logins.

## Secrets and backups

Keep `.env` and full backups private. Saved desktop logins, your saved secrets and Google OAuth tokens are encrypted
in SQLite. A plugin can use a saved secret only by the name it declares, after you approve that version, and no model
sees the value ([Saved secrets](../plugins/reference.md#saved-secrets)).
The master key is kept in the environment file when Dom generates one. Someone with the database and that key
can decrypt stored credentials. A saved desktop login also enters the desktop session when you authorize its use.
See [saved logins](../guides/desktop.md#desktop-permissions-and-saved-logins) and
[backup and key rotation](../guides/back-up-and-restore.md#rotate-the-encryption-key).

For a published dashboard, use owner-only [Cloudflare Access](../guides/dashboard.md). The bearer-token mode
is for loopback access.
