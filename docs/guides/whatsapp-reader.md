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

- **The reader**, one small Swift program in an app bundle, and the only thing you give access to WhatsApp's data.
  It links only macOS's own libraries, has no network code, starts no other program and takes no arguments. It runs
  only when `dom-wa` asks.
- **`dom-wa`**, the command you type. It has no special access and never opens WhatsApp's files.

Each run reads WhatsApp's database and its write-ahead log into memory with plain reads (no lock, no writes), replays
the log's finished transactions as SQLite would, and opens the result in memory only, read-only. **No copy goes to
disk.** Before counting anything it checks that the database still looks as expected, and reads nothing if it
doesn't. None of what is known about that database comes from WhatsApp, so a WhatsApp update can stop the reader.

The app is signed with macOS's hardened runtime and no exceptions to it, so no other code can be loaded into it.
macOS ties the access you grant to the app's code hash: change anything in a copy of the app and the copy loses it.
That code hash is the real gate. The build also fails when the program imports any function it didn't before, or
one that could reach the network, start a program or look up code by name, but that is only a tripwire that makes a
person look at the change.

The reader opens its own folder once and reaches every file in it through that open folder, so a link swapped in
afterwards can't steer it into writing or deleting anywhere else.

## Install

You need the WhatsApp Mac app, linked to your phone, Xcode or its command line tools (`xcrun swift --version` should
work), and a [checkout of Dom](../../CONTRIBUTING.md#set-up-a-checkout) on that Mac.

1. Build the reader from a clean checkout of the commit that was reviewed, and install it:

   ```sh
   git status
   git log -1 --format=%H
   uv run python scripts/build_whatsapp_reader.py
   ```

   Before the build, `git status` should show nothing changed or untracked, and the second line should be the reviewed
   commit. Whatever is in the checkout is what gets the access, so don't build from one with local changes.

   It builds in a private temporary folder, then asks for your password to copy the app to
   `/Applications/DomWhatsAppReader.app`, owned by root so nothing running as you can change it. It prints the app's
   **code hash**. Nothing is left in `dist/`.

2. Set up the reader with that hash:

   ```sh
   uv run dom-wa setup --code-hash <the hash the build printed>
   ```

   `setup` refuses an app that isn't owned by root, has a broken or incomplete signature, lacks the hardened runtime,
   asks for exceptions to it, holds links that lead out of the app, or isn't the one you built.

3. Turn the reader on by setting `enabled = true` in
   `~/Library/Application Support/DomWhatsApp/config.toml`. Until then it opens nothing.

4. Give it access, the narrower way first. Run `uv run dom-wa doctor`. If macOS asks whether DomWhatsAppReader may
   access data from other apps, allow it and run `doctor` again. Only if it still says access was refused, add
   `/Applications/DomWhatsAppReader.app` under **System Settings → Privacy & Security → Full Disk Access**. Don't
   grant either to Terminal or to Python.

Keep `enabled = false` whenever you aren't testing, and remove the grant when you're done with it.

Without a signing certificate the build is signed ad hoc, so macOS forgets the grant after each rebuild.
`--identity "<certificate name>"` uses a certificate from your keychain.

## Check it

```sh
uv run dom-wa doctor
```

`doctor` prints table and column names, counts of message type codes, and how long the read took. It prints no
messages and no names of people or chats. `problems` should be an empty list.

### Before you rely on it

Worth doing once, after the first `doctor` works:

- The app was built from a clean checkout of the reviewed commit (see Install).
- `codesign -dvvv /Applications/DomWhatsAppReader.app` shows `flags=…(…runtime)` and the code hash the build
  printed, and `codesign -d --entitlements - /Applications/DomWhatsAppReader.app` shows no entitlements.
- `ls -le /Applications/DomWhatsAppReader.app` and its contents show `root wheel`, and nothing writable by group or
  others.
- A changed copy gets nothing: `cp -R /Applications/DomWhatsAppReader.app /tmp/Copy.app`, change it (for example
  `codesign --force --options runtime --sign - --identifier other /tmp/Copy.app`), and run
  `uv run dom-wa doctor --app /tmp/Copy.app`. It must say access was refused. Then `rm -rf /tmp/Copy.app`. (An
  unchanged copy is the same code with the same fixed paths, so it may keep the grant; that gives nothing extra.)
- No copy of the database appears: while `doctor` runs, `ls "$TMPDIR"` and `~/Library/Application Support/DomWhatsApp`
  show no database file.
- `tmutil isexcluded ~/Library/Application\ Support/DomWhatsApp` says it's excluded. Other backup or sync tools
  (cloud drives, Backblaze and the like) need the same folder excluded by hand.
- `uv run dom-wa purge` removes that folder, and nothing else.
- When you finish testing, set `enabled = false` and remove the grant in System Settings.

## Pick chats

Nothing is read from any chat until you add it.

```sh
uv run dom-wa chats
uv run dom-wa allow <id> --as "Family"
uv run dom-wa allow <id> --as "Club" --level activity
uv run dom-wa status
uv run dom-wa remove "Family"
```

`chats` lists each chat's ID, kind, last activity and name, never its messages. `--as` is your own label for it.
Only direct chats and groups can be added. `--level activity` takes who, when and what kind of message, without text
or captions; consider it for large groups. **Don't add chats with disappearing messages**: the reader can't detect
them yet.

## Dry run

```sh
uv run dom-wa dry-run
```

For each allowed chat it counts the messages from the last 14 days (`window_days` in `config.toml`), by kind, and how
many have text or a caption. It reads no message text out of the database, prints no messages or sender names, saves
nothing and sends nothing. Rows whose ids aren't text are skipped and counted rather than stopping the chat.

What a later version would carry is set out in the [design](../superpowers/specs/2026-12-whatsapp-mac-reader.md):
text and captions with likely secrets blanked, media as kind, caption and length only, and senders as names or
"member 1", never phone numbers or addresses.

## Trying a test chat

How WhatsApp stores edits, "delete for everyone" and disappearing messages isn't reliably known. To help settle it,
add a chat you made for testing, run `doctor`, edit or delete a message there, wait for the Mac app to sync, and run
`doctor` again. Compare that chat's `message_types` counts.

## What to know before granting access

**An accepted risk.** Other software running under your account can write the reader's request, config and
allowlist files, and start the reader. After you grant access, such software could get the list `dom-wa chats`
shows (every chat's name, kind, member count and last activity). By adding every chat to the allowlist and asking
for a `dry-run`, it could also learn every chat's message counts by kind and its oldest and newest message times.
It can't read any of that by itself today. None of those answers holds message text, and the reader never writes
the database or any of its text to disk. This is why the reader should stay off (`enabled = false`) outside testing.

## Turn it off

| To | Do this |
| --- | --- |
| Stop it reading | Set `enabled = false` |
| Take away its access | Remove it in System Settings → Privacy & Security (Full Disk Access, or the app data list) |
| Delete its files on the Mac | `uv run dom-wa purge` |
| Uninstall | `launchctl bootout gui/$(id -u)/io.github.lcwlouis.dom.whatsapp-reader`, then delete `~/Library/LaunchAgents/io.github.lcwlouis.dom.whatsapp-reader.plist` and the app (`sudo rm -rf /Applications/DomWhatsAppReader.app`) |

## Files

In `~/Library/Application Support/DomWhatsApp/` (readable only by you, and excluded from Time Machine by
`dom-wa setup`): `config.toml`, `allowlist.json` (hashed chat ids, your labels and levels), `key` (the secret
behind those hashes, made by `setup`) and `reader.lock`. Requests and answers pass through the same folder and are
deleted once read, or when `dom-wa` is interrupted.

## When it doesn't work

| Message | Meaning |
| --- | --- |
| The reader is off | `enabled` isn't `true` |
| macOS refused access | The reader has no access yet, or lost it after a rebuild |
| No WhatsApp database found | The Mac app isn't installed or linked |
| The reader did not answer | The app isn't installed where `setup` pointed, or it failed to start |
| Not shaped as expected | WhatsApp changed its database. The listed table and column names say where; nothing was read |
| Did not pass SQLite's check | The database, or what was read of it, is damaged. Try again; WhatsApp may have been mid-write |
| Not the reader you built | `setup` found another app, or a different build, at that place. Build and install again |
