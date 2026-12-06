# WhatsApp reader for the Mac

A first, offline step towards Dom knowing what is going on in the WhatsApp chats you pick. It reads the database of
the official WhatsApp Mac app and **never sends a message, marks anything as read or talks to WhatsApp**.

**This version only checks and counts.** Nothing goes to Dom, your Pi or any model. It answers one question: can
your chats be read safely on this Mac? Sending them to Dom comes later, as set out in the
[design](../superpowers/specs/2026-12-whatsapp-mac-reader.md).

WhatsApp doesn't sanction this. Its [terms](https://www.whatsapp.com/legal/terms-of-service) broadly restrict
accessing or copying data by "automated or other means". Reading a local file sends nothing to WhatsApp, but the
terms are wide and this is not legal advice. The other people in your chats haven't agreed to it either.

## What it is

- **The reader**, a small app that you give Full Disk Access. It has no network code, starts no other program and
  accepts no arguments. It runs only when `dom-wa` asks.
- **`dom-wa`**, the command you type. It has no special access and never opens WhatsApp's files.

Each run makes an instant copy of WhatsApp's database in macOS's temporary folder, checks it, reads the copy and
deletes it. For those seconds the copy holds every chat. Before reading any message, the reader checks that the
database still looks as expected, and reads nothing if it doesn't. None of what is known about that database comes
from WhatsApp, so a WhatsApp update can stop the reader.

## Install

You need the WhatsApp Mac app, linked to your phone, and a [checkout of Dom](../../CONTRIBUTING.md#set-up-a-checkout)
on that Mac.

1. Build the app:

   ```sh
   uv run python scripts/build_whatsapp_reader.py
   ```

2. Install it owned by root, using the commands the build prints. Anything that could rewrite the app could use its
   Full Disk Access, so `dom-wa setup` refuses one that your account can change.

3. Set up the reader:

   ```sh
   uv run dom-wa setup
   ```

4. In **System Settings → Privacy & Security → Full Disk Access**, add `/Applications/DomWhatsAppReader.app`. Don't
   grant it to Terminal or to Python.

5. Turn the reader on by setting `enabled = true` in
   `~/Library/Application Support/DomWhatsApp/config.toml`. Until then it opens nothing.

Without a signing certificate the build is signed ad hoc, so macOS forgets the Full Disk Access grant after each
rebuild. `--identity "<certificate name>"` uses a certificate from your keychain.

## Check it

```sh
uv run dom-wa doctor
```

`doctor` prints table and column names, counts of message type codes, and how long the copy took. It prints no
messages and no names of people or chats. `problems` should be an empty list.

## Pick chats

Nothing is read from any chat until you add it.

```sh
uv run dom-wa chats                              # id, kind, last activity and name; no messages
uv run dom-wa allow <id> --as "Family"           # your own label for it
uv run dom-wa allow <id> --as "Club" --level activity
uv run dom-wa status
uv run dom-wa remove "Family"
```

Only direct chats and groups can be added. `--level activity` takes who, when and what kind of message, without text
or captions; consider it for large groups. **Don't add chats with disappearing messages**: the reader can't detect
them yet.

## Dry run

```sh
uv run dom-wa dry-run
```

For each allowed chat it counts the messages from the last 14 days (`window_days` in `config.toml`), by kind, and
says how many likely secrets would be blanked. It prints no messages or sender names, saves nothing and sends nothing.

What a later version would carry, and this one prepares in memory only:

- text and captions, with credentials, one-time codes and card numbers replaced by `[redacted]` (common shapes only);
- for media, the kind, caption and length. Files, thumbnails, paths, links to media, keys, locations and contact
  cards are never read out;
- senders as their saved or push name, or "member 1". Phone numbers and addresses are replaced by keyed hashes.

## Trying a test chat

How WhatsApp stores edits, "delete for everyone" and disappearing messages isn't reliably known. To help settle it,
add a chat you made for testing, run `doctor`, edit or delete a message there, wait for the Mac app to sync, and run
`doctor` again. Compare that chat's `message_types` counts.

## What to know before granting access

Other software running under your account can write the reader's request, config and allowlist files. After you
grant access, such software could get the list `dom-wa chats` shows (chat names, kinds, member counts and last
activity) and the counts from `doctor` and `dry-run`, which it can't read by itself today. None of those answers
holds message text.

## Turn it off

| To | Do this |
| --- | --- |
| Stop it reading | Set `enabled = false` |
| Take away its access | Remove it under Full Disk Access |
| Delete its files on the Mac | `uv run dom-wa purge` |
| Uninstall | `launchctl bootout gui/$(id -u)/io.github.lcwlouis.dom.whatsapp-reader`, then delete `~/Library/LaunchAgents/io.github.lcwlouis.dom.whatsapp-reader.plist` and the app (`sudo rm -rf /Applications/DomWhatsAppReader.app`) |

## Files

In `~/Library/Application Support/DomWhatsApp/` (readable only by you, and excluded from Time Machine by
`dom-wa setup`): `config.toml`, `allowlist.json` (hashed chat ids, your labels and levels) and `key` (the secret
behind those hashes). Requests and answers pass through the same folder and are deleted once read.

## When it doesn't work

| Message | Meaning |
| --- | --- |
| The reader is off | `enabled` isn't `true` |
| macOS refused access | Full Disk Access is missing, or was lost after a rebuild |
| No WhatsApp database found | The Mac app isn't installed or linked |
| The reader did not answer | The app isn't installed where `setup` pointed, or it failed to start |
| Not shaped as expected | WhatsApp changed its database. The listed table and column names say where; nothing was read |
