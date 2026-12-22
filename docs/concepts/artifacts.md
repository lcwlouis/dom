# Private artifacts

An artifact is a Markdown document or a code draft in the owner's private conversation with Dom.
The Library lists the owner's documents across threads. Dashboard search finds them by title and opens the
current version. A card identifies a specific version.
Opening the first card after an edit still shows version 1. A forwarded link grants no access.
The source is text. Saving it does not run code or add it to the memory index.

## Working on a draft

In your private chat, try “Create a private Markdown artifact with a weekend itinerary.”
Open the card in Chat or go to **Library → Artifacts**. With a dashboard URL configured,
Telegram also offers Open and Download. Sign in with the owner account to use those links.

Reply to the card or select the version in Chat and ask Dom to change a section.
If two drafts could match, select one explicitly. Dom reads the whole version before rewriting
it. For a long draft, ask for one change and quote a distinctive passage. Once Dom has read
that passage, he can replace it if it occurs exactly once in the selected version. Everything
outside the passage stays byte for byte the same. If the wording occurs twice, include a little
more surrounding text. For a large rewrite, use **Edit** in **Library → Artifacts**.

The configured chat model provider can see the text Dom reads. Dom keeps only timing and
event types in the debug trace for turns that use this tool. You can also edit directly
in the reader without asking the model. Use **Compare** to check changes before restoring.

## Versions and limits

Each save records a complete UTF-8 copy, its author and time. Edits and restores append versions.
Restoring version 1 while version 3 is current makes version 4 and leaves the other three readable.
If another edit reached Dom first, the stale save or deletion fails. Keep your draft, compare it with
the latest version and decide what to save.

| Limit | Maximum |
| --- | ---: |
| Body of one version | 128 KiB (131,072 UTF-8 bytes) |
| All version bodies for one owner, including restores | 32 MiB |
| Versions per document, including the original | 100 |
| Documents per owner | 250 |
| Single-line title | 160 characters |
| Optional code language hint | 40 characters |

A save beyond a limit fails. History has no automatic expiry. Download any versions you need before
deleting a document to make room. Telegram delivery is separate from saving. If a send fails or its
outcome is uncertain, look in the Library. Dom records the send attempt before sending to avoid
posting the same card twice after a restart. If a reply is interrupted after a save, Dom
checks which version the original request saved before confirming it. A later edit can
make a different version current.

## Deletion and backups

Delete removes the document, all versions and card references from the live database. Old links stop
working. Dom keeps a digest of the creation request ID so a delayed retry cannot recreate a deleted
document. Deletion does not erase chat messages, downloads, earlier backups or copies already sent.
Restoring an older backup can bring deleted content back.

Before upgrading to schema 85, run `dom backup <home>` and keep the archive private. The database
contains the full text of every saved version. Dom also keeps the latest three pre-migration database
snapshots. Regular backups keep seven archives by default. The separate pre-update backups keep three.

To roll back, stop Dom and move the current home aside. Restore the pre-upgrade archive into an empty
home with `dom restore <archive> <home>`. Use the matching older release and run `dom doctor <home>`
before restarting. Changes after that archive, including new artifacts, will be absent. To recover
newer versions, restore an archive that contains them with a compatible release.
See [Back up and restore Dom](../guides/back-up-and-restore.md).
