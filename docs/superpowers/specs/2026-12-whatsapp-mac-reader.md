# WhatsApp reader for the Mac (read-only): design proposal

Status: approved by the owner on 2026-12-06. Slice 1 (the offline reader) is built; see
[Slice 1 as built](#slice-1-as-built), which replaces the frozen Python bundle and the on-disk clone below with a
compiled Swift reader that reads into memory. Slices 2 and 3 are not built.

Goal: Dom knows what is going on in the WhatsApp chats the owner picks. The owner uses an iPhone, Dom runs on a
Raspberry Pi, and the Mac is on only some of the time.

## Summary

- The official WhatsApp Mac app keeps a local SQLite database. A small reader on the Mac reads a throwaway clone of
  it. It never talks to WhatsApp and has no way to send.
- Only chats approved on the Mac are read, and the Pi asks once more in Telegram before storing a new one.
- The process with Full Disk Access (FDA) has no network code and starts no other program. A second, unprivileged agent
  sends its output to the Pi over SSH, to a key that can run one command.
- The Pi keeps the messages in a separate `whatsapp.db`, for 14 days by default, outside backups, memory, the search
  index and every other chat.
- Receiving messages costs no model calls. Dom uses them when the owner asks, as a one-line hint when the owner names a
  chat, and optionally inside the existing morning plan and evening wrap-up.

Rejected before this design (owner decision): anything on iOS (no access), and WhatsApp Web automation or unofficial
clients (ban risk).

Not a sanctioned integration. WhatsApp's [terms](https://www.whatsapp.com/legal/terms-of-service) broadly restrict
accessing or copying "through automated or other means" and collecting user information "in any impermissible or
unauthorized manner". Reading a local file sends nothing to WhatsApp, so there is no client behaviour for the service
to detect, but the terms are wide and this is not legal advice.

## Architecture

```text
Mac (sometimes on)                                          Raspberry Pi (Dom)

WhatsApp.app ──writes──> ChatStorage.sqlite (+ -wal)
                              │ clone, verify, read, delete
                    ┌─────────▼──────────┐
                    │ reader (has FDA)   │  allowlist, filtering, redaction
                    │ no network         │
                    └──┬──────────────▲──┘
             outbox/pending.json   inbox/ack.json
                    ┌──▼──────────────┴──┐      SSH, forced command      ┌──────────────────────┐
                    │ shipper (no FDA)   │ ───────────────────────────>  │ dom whatsapp-receive │
                    └────────────────────┘ <───────── ack ─────────────  │  -> whatsapp.db      │
                                                                         │  -> owner DM only    │
                                                                         └──────────────────────┘
```

## 1. Mac-side reader

### What we know about the database

Nothing here was checked against a real database. It comes from public readers and forensic notes, several of them for
the iOS file of the same name. Treat every row as an assumption that the schema gate (below) must confirm.

Location: `~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite`, a Core Data store in WAL
mode, with `ContactsV2.sqlite`, `LID.sqlite` and a `Message/` media folder beside it
([whatsapp-reader][wr], [whatsapp-wrapper][ww]).

| Item | Used for | Confidence and sources |
|---|---|---|
| `ZWACHATSESSION`: `Z_PK`, `ZCONTACTJID`, `ZPARTNERNAME`, `ZSESSIONTYPE`, `ZLASTMESSAGEDATE` | chat list and identity | High. [wr], [msgvault], [Belkasoft][belka] |
| `ZSESSIONTYPE`: 0 direct, 1 group, 2 broadcast, 3 status | refusing non-chats | Medium: observed by one project ([wr]) |
| JID suffix: `@s.whatsapp.net` or `@lid` direct, `@g.us` group | second check on chat kind | High. [msgvault], [ww] |
| `ZWAMESSAGE`: `Z_PK`, `ZCHATSESSION`, `ZISFROMME`, `ZMESSAGEDATE`, `ZTEXT`, `ZMESSAGETYPE`, `ZSTANZAID`, `ZFROMJID`, `ZGROUPMEMBER`, `ZMEDIAITEM` | messages | High. [msgvault], [wr], [Exporter][kn], [kacos2000][kac] |
| Dates are seconds since 2001-01-01 UTC | timestamps | High. All of the above |
| `ZMESSAGETYPE`: 0 text, 1 image, 2 video, 3 voice, 4 contact, 5 location, 7 link, 8 document, 15 sticker, 46 poll | type allowlist | Medium: empirical, the lists only partly overlap ([wr], [ww]) |
| 6 group event, 10 system, 14 deleted, 28 disappearing-message notice, 59 video call | skipped | Low to medium. 14 comes from an iOS exporter only ([kn]) |
| `ZWAMEDIAITEM`: `Z_PK`, `ZTITLE` (caption), `ZMOVIEDURATION`, `ZMETADATA` | captions, duration, quoted reply | Medium. Captions live here, not in `ZTEXT` ([ww], [Leahy][leahy]). The quoted message id is protobuf field 5 of `ZMETADATA` ([msgvault], [kn]) |
| `ZWAGROUPMEMBER.ZMEMBERJID` (often `@lid`), `ZWAPROFILEPUSHNAME`, `ZWAADDRESSBOOKCONTACT` | sender names | Medium. Sources disagree on whether `ZWAGROUPMEMBER.ZCONTACTNAME` is filled; [wr] says it is always empty and that `ZWAMESSAGE.ZPUSHNAME` holds protobuf |
| `Z_METADATA.Z_UUID` | noticing a rebuilt store | Medium. [msgvault] |
| How edits, delete-for-everyone, disappearing and view-once messages look | | **Unknown.** No reliable source found; see the spike |

Known limits of a linked Mac: history starts around when it was linked, and media is downloaded lazily ([wr]).

### Process and Full Disk Access

macOS refuses access to that folder without a grant. FDA given to a general tool is far too broad, so:

| Option | Verdict |
|---|---|
| FDA to Terminal, a shell or `launchd` wrapper script | Rejected. Every script run through it can read the whole disk, and a wrapper can become the process macOS holds responsible ([example][tccw]) |
| FDA to a Python interpreter | Rejected. Any code that interpreter can be told to run inherits the grant |
| **A single-purpose app bundle holding a frozen Python reader (stdlib only)** | **Recommended.** One identity to grant, no `-c`, no scripts, same language and tests as Dom |
| A small Swift binary using the system SQLite | Good alternative: smaller and no freezing tool, but a second language and macOS-only tests |

Rules for the FDA process:

- Fixed input paths compiled in. No arguments that name a file or a command.
- No sockets and no subprocesses. This matters: an `ssh` child of an FDA process can inherit its access, and
  `~/.ssh/config` can make `ssh` run anything. So sending is a separate agent.
- Signed with the hardened runtime. With an ad-hoc signature, each rebuild changes the code hash and the owner has to
  grant FDA again. The reader is therefore installed and versioned apart from Dom releases, and changes rarely.
- The launchd plist runs the bundle's executable directly and sets `AssociatedBundleIdentifiers`
  ([Apple forum][fda-forum], [launchd notes][nunn]).

Apple announced tighter FDA granting in [October 2026][apple-oct], and the [macOS 27.3 beta 2 notes][apple-nov] add
guidance toward granting only the folders an app needs, with existing grants kept. The spike should check whether a
grant for just the WhatsApp folder, or the narrower "access data from other apps" consent, is enough. If either is, use
it in place of FDA.

**Residual risk, stated plainly.** The reader's allowlist and output are files owned by the logged-in user. Other
software running as that user could add a chat to the allowlist and read the output, which it could not do directly
today. Mitigations in v1: every allowlist change is reported to the Pi and announced in the owner DM, and the Pi stores
nothing from a new chat until the owner confirms. A preventive control (a Keychain-sealed allowlist with an on-screen
confirmation) is possible later; see open question 8.

### Schedule

Two user LaunchAgents:

- `reader`: `RunAtLoad`, `StartInterval` 600. Exits when done. It skips the clone when the database and WAL are
  unchanged and no ack, allowlist or setting changed.
- `shipper`: `RunAtLoad`, `WatchPaths` on the outbox, `StartInterval` 600. Uses `/usr/bin/ssh` in batch mode.

Sleep and power-off need nothing special: the next run reconciles. The WhatsApp app must be running (or have run) to
sync from the phone, so every batch carries the newest message time, and Dom always says how old the picture is.

### Reading safely while WhatsApp runs

The reader never opens the live database with SQLite.

1. Record inode, size and nanosecond mtime of the database, and the WAL header (salts and checkpoint sequence).
2. Clone the database and then `-wal` with APFS `clonefile` into a new 0700 folder under the per-user temp folder.
   Never copy `-shm`: it is a rebuildable index, and a stale one can break recovery ([wr]).
3. Check again. If the main file changed or the WAL header changed, a checkpoint or reset ran in between: delete the
   clone and retry (up to five times, then wait for the next run). Appends to the WAL are fine, since recovery stops at
   the last complete commit.
4. Open the **clone** (writable, so recovery can run), set `trusted_schema=OFF`, run `quick_check` on the tables used,
   then set `query_only=ON`.
5. Read, close and delete the folder in a `finally` block. Each start also removes leftovers.

`ContactsV2.sqlite`, if used for saved names, is cloned the same way and queried only for senders in allowed chats.
`LID.sqlite` and the preferences file are not read in v1.

The clone holds every chat in plaintext for a few seconds. That is the price of never opening WhatsApp's files with
SQLite.

Alternatives: a live `mode=ro` connection (or the [backup API][backup]) gives a snapshot by construction and never puts
a full copy elsewhere, but SQLite still maps and may write the live `-shm`, a long read can hold back WhatsApp's
checkpoints, and one project reports that read-only opening fails there ([wr]), while another does it ([ww]).
`immutable=1` is ruled out because the file changes underneath it ([SQLite URI docs][uri]). If cloning proves
unreliable in the spike, the live read of allowlisted rows in one short transaction is the fallback.

### Incremental sync

A single high-water mark on `Z_PK` or date would miss edits, deletions, late history sync and a rebuilt store. The
retention window is small, so the reader reconciles it instead:

- For each allowed chat, read all rows dated inside the window and build the outgoing record.
- A local manifest holds, for each message ever put in an outgoing batch: chat key, message key, and a keyed hash of
  the version the Pi last **acknowledged** (empty until then). No text.
- No acknowledged hash, or a different one: upsert (covers new messages and edits). Key gone from WhatsApp, or the
  row's type now unsupported or deleted: delete, even if the upsert was never acknowledged, since it may have arrived.
  Rows that merely age out of the window are dropped from the manifest; the Pi expires them itself.
- Chat key is an HMAC of the chat JID with a Mac-only secret. Message key is an HMAC of chat JID, `ZSTANZAID`, direction
  and sender, plus the timestamp when stanza ids collide ([msgvault] sees duplicates). Neither depends on `Z_PK`, so a
  restored or relinked store does not duplicate history.
- A changed `Z_METADATA.Z_UUID` means a new store. Upserts continue, deletions are held for that run, and the owner is
  told.

### Schema gate: fail closed

Before reading any content:

1. **Structure.** Every table and column in the table above that the reader uses exists with a compatible type.
2. **Meaning.** On allowed chats: session type agrees with the JID suffix, `ZISFROMME` is 0 or 1, dates fall between
   2009 and tomorrow, text-type rows hold text, incoming group rows mostly resolve to a member.
3. **Identity.** Each allowlisted JID matches exactly one session. Chats are looked up by JID, never by `Z_PK`.

A failure in 1 or 2 (more than 1% of sampled rows for 2) stops the run: no upserts, **no deletes**, a content-free
`schema_changed` status to the Pi, and one notice to the owner. An unknown message type is not a failure: the row is
skipped and counted. A changed Core Data model version with everything above intact continues and is reported.

## 2. Allowlist

Empty by default. Nothing is read until a chat is added.

```sh
dom-wa chats                     # asks the reader for a list: names, kind, last activity; no messages
dom-wa allow 3 --as "Family"     # owner-chosen label; options: --level full|activity
dom-wa remove Family             # also asks the Pi to delete what it holds
dom-wa pause | resume | status | purge
```

`dom-wa` has no FDA. It leaves a request file, starts the reader through launchd, shows the answer and deletes it.

- The allowlist lives on the Mac and is the authority on what is read. The Pi can only narrow it (decline, pause,
  forget, shorter window). It can never add a chat.
- A newly allowed chat is first announced without messages, and Dom sends a card: "Share **Family** (WhatsApp group)
  with me?" The reader sends its content only after an ack says the owner tapped Allow.
- Only direct chats and groups can be added. Status, broadcast lists, channels and anything unrecognised are refused.
- Groups and direct chats are opted in one at a time; there is no "all groups". Groups carry many bystanders, so the
  approval card says how many members the group has, and `--level activity` is suggested for large ones.
- `level`: `full` sends text. `activity` sends only who, when and what kind, with no text or captions.
- The Pi sees the owner's label, never the group subject (any member can change a subject) and never a phone number or
  JID. A sender is their saved or push name; without one, "member 1", "member 2".

**Media: references only.** Sent: kind, caption, duration, and for polls and documents nothing beyond kind and caption
in v1. Never sent or opened: files, thumbnails, local paths, URLs, media keys, coordinates, contact cards. The reader
never opens `Message/`.

## 3. Privacy

### Other people's messages

The people in these chats did not agree to Dom. The design limits the effect: per-chat opt-in, a short window, no
profiles of them, nothing repeated outside the owner DM. Whether to tell them is the owner's call (open question 1).

### What leaves the Mac

| Choice | Verdict |
|---|---|
| **Raw text of allowed chats, inside the window** | **Recommended.** Accurate, deletions and edits can be honoured, no model on the Mac |
| Summaries made on the Mac | Needs a model run on a machine that is rarely on, loses detail, and a summary cannot follow a later deletion |
| Both | The cost of both, and two things to forget |

Per chat, `activity` level is the lighter option. Before anything is written to the outbox, the reader replaces
credentials (reusing `dom/secret_patterns.py`), one-time codes and card-like numbers with `[redacted]`. This catches
common shapes only.

WhatsApp text that Dom uses in a reply goes to whichever provider serves the owner DM's chat route (and its fallback).
Triage, embeddings, memory, escalation, subscription agents, media and studio models never receive it.

### Storage on the Pi, and retention

New file `<home>/whatsapp.db`, mode 0600, with its own connection, `secure_delete=ON` and a keyword (FTS5) index.

Why not the existing `messages` table: it feeds the memory pass, the knowledge mirror and **per-line embeddings** (a
model cost for every message), global search, transcripts, the chat list and authorisation, and backups. Why not
`memory/`: those files go into prompts.

- `[whatsapp] retention_days`, default 14, counted from message time. Purged hourly and at start. The reader uses the
  same window, or a shorter one.
- Excluded from `dom backup`, as `traces.db` already is (`dom/backup.py`). Deletions never go to the 30-day deletion
  archive (`dom/deletion.py`). After a restore the Mac refills the window: the receiver reports an empty store and the
  reader resets its manifest.
- Deleting a message on WhatsApp deletes it on the Pi **once the Mac next runs**. While the Mac is off, the Pi can keep
  a message the sender already removed, up to the retention limit. This applies to disappearing messages too.
- No encryption beyond file permissions in v1: the key would sit beside the data. The Pi's disk is the boundary.
- On the Mac: manifest (hashes), one `pending.json` of unsent allowed messages, config and key, all under
  `~/Library/Application Support/DomWhatsApp/` (0700) and excluded from Time Machine.

### Fit with Dom's visibility scopes

Today `messages.visibility_scope` is `owner_private`, `global_public` or `chat:<id>` (`dom/models.py`), and the private
scopes are filtered in code (`dom/store/store.py`, `dom/knowledge.py`). Memory imports keep no copy of the upload and
file facts only into `private/USER.md` after approval (`dom/memory_import.py`). The knowledge index mirrors `messages`
and notes (`dom/knowledge.py`). There is no scope for third-party data held for the owner.

Rules, all enforced in code:

1. Everything in `whatsapp.db` is owner-private by construction. Only the owner DM, with the owner as sender, can reach
   it (the same test the `search` tool uses in `dom/tools.py`). Groups, friend DMs, guests, plugins, desktop and self
   work, file tools, self-inspection, global and dashboard search have no path to it.
2. WhatsApp content never enters `memory/`, `private/`, people notes, the knowledge index, noticings, reflection or
   openers. Dom remembers something from WhatsApp only when the owner says it to Dom in their own words.
3. A reply Dom composed with WhatsApp content in its prompt is an ordinary owner DM row (`owner_private`) with a new
   `wa_seen` mark, in the spirit of `pac_seen`. Marked rows stay in the owner DM window and Talk, are skipped by the
   memory pass, knowledge mirror, noticings and search, and are written to transcripts without their text.
4. Debug traces replace WhatsApp blocks with a count. Turn log rows hold no content.
5. Never quoted elsewhere: besides rule 1, while a marked row is in the owner DM window, anything bound for another
   chat or an outside service needs an approval card, with auto-send and standing "Allow" settings ignored.

### Untrusted text

Anyone in an allowed chat can type instructions to Dom. So:

- Content is wrapped with `untrusted()` (`dom/desktop/tools.py`), as Gmail and Drive results are.
- Once the `whatsapp` tool has returned, the rest of that turn is tool-free and text-only: no other tool, media,
  sticker, private note or cross-chat action, and link previews are off (a preview fetch could carry data out).
- The scheduled plans are already composed tool-free (`dom/assistant.py`).

This limits what injected text can do in that turn. It cannot stop it from skewing what Dom tells the owner, and a
later turn still sees Dom's reply, which is why rule 5 exists.

### Off switches

| Where | Action | Effect |
|---|---|---|
| Telegram | `/whatsapp off` | At once: Dom cannot read the store, the receiver refuses content, the ack tells the Mac to pause |
| Telegram | `/whatsapp forget [chat]` | Deletes stored messages, redacts marked replies, removes the chat's approval |
| Mac | `dom-wa pause`, `dom-wa purge`, or unload the agents | Stops reading; purge clears Mac files and asks the Pi to forget |
| macOS | Remove the Full Disk Access grant | The reader can read nothing, whatever its config says |
| Pi | Remove the SSH key from `authorized_keys` | Nothing more arrives |

`[whatsapp] enabled` is `false` by default.

## 4. Transport to the Pi

### What the repo has today

There is no endpoint for another machine to push data into Dom. `/api/memory/import` is an owner dashboard action that
makes memory proposals with model calls. The studio client and remote desktop hosts are the other direction: the Pi
calls them with a bearer token. The dashboard listens on loopback or a bridge address and accepts a Cloudflare Access
assertion or a loopback development token (`dom/web/auth.py`); either is full owner access.

| Option | Verdict |
|---|---|
| **Push over SSH to a forced command** | **Recommended.** Encrypted end to end, no new listener or web auth, the key can do one thing, works on the LAN or a private VPN |
| Push to a new dashboard route through Cloudflare Access | Works away from home. Needs its **own** Access application and audience plus a per-device signature: a service token added to the dashboard's application would open the whole dashboard whenever `access_emails` is empty. Cloudflare would see the plaintext unless payloads are also sealed. Later option |
| Push with the dashboard token | Rejected: puts full dashboard control on the Mac |
| Pi pulls from the Mac (as with the studio) | Rejected: needs a listener on a laptop that moves and sleeps |

Setup on the Pi, one line in `authorized_keys` (placeholders shown):

```text
restrict,command="cd /home/<user>/dom/app && .venv/bin/python -m dom whatsapp-receive /home/<user>/dom/instance" ssh-ed25519 <public key> dom-whatsapp
```

`dom whatsapp-receive` reads one batch on stdin (capped at 2 MB and 2,000 messages, 4,000 characters per message),
validates it strictly, applies it to `whatsapp.db` in one transaction and prints an ack. It never returns message
content, so a stolen key cannot read anything. It could push false messages; removing the key ends that. It works
whether or not `dom run` is up, and Dom picks up cards and notices on its next tick.

### Batch and ack

```json
{"v": 1, "device": "…", "seq": 42, "batch_id": "…", "generated_at": "…",
 "status": {"state": "ok", "newest_message_at": "…", "reader": "…", "schema": "…", "skipped_types": 3},
 "chats": [{"chat_key": "…", "label": "Family", "kind": "group", "level": "full", "members": 6}],
 "upserts": [{"chat_key": "…", "msg_key": "…", "at": "…", "from_me": false, "sender_key": "…", "sender": "Sam",
              "kind": "image", "text": "", "media": {"caption": "…"}, "reply_to": "…"}],
 "deletes": [{"chat_key": "…", "msg_key": "…"}]}
```

The ack names the batch and says what was applied and held, plus the Pi's controls: paused, declined or forgotten
chats, window length, and whether its store is empty. Batches are idempotent, and the Pi rejects a `seq` older than the
last one applied.

### Offline queueing

WhatsApp's database is the queue. `pending.json` is always one file holding the difference between the current window
and what the Pi has acknowledged, rebuilt on each run and replaced atomically (split into successive batches when
large). If the Pi is unreachable it does not grow without bound, and the text of a message deleted before it was sent
drops out of it. Acknowledged hashes advance only on an ack. The shipper backs off and retries.

## 5. How Dom uses it

No model call is made because a WhatsApp message arrived.

| Behaviour | Model spend | v1 |
|---|---|---|
| `/whatsapp`: state, last sync, per-chat counts since yesterday. Code only | None | Yes |
| `whatsapp` tool in the owner DM: `overview`, `read` (chat, since), `search` (keyword). "What did I miss in Family?" | Only in turns the owner starts (one tool round, bounded result) | Yes |
| Hint: when the owner's message names a chat label or an alias the owner gave it, the turn note gets "WhatsApp Family: 12 new since yesterday, as of 09:40". Counts only, no message text | A few tokens on an existing turn | Yes |
| Digest: with assistant mode on, a capped, fenced excerpt (about 6,000 characters) joins its morning plan and evening wrap-up | No call per message. Larger input; on a day with nothing else, it can be the reason one of the two plans is written | Yes, off by default (`[whatsapp] in_plans`) |
| Alerts on new messages, per-message triage or urgency | Per message | No |
| Embeddings, memory pass, noticings or openers over WhatsApp | Per message or per night | No |
| Sending or drafting replies into WhatsApp | | Never |

Every result and digest carries "as of" times for both the last sync and the newest message, and Dom says so when the
Mac has not synced for a day. Dom must not read silence as "nothing happened".

## 6. Failure modes

| Failure | Behaviour |
|---|---|
| No Full Disk Access, or lost after a rebuild | `no_access` status, no content, one owner notice |
| WhatsApp not installed, logged out or database missing | `db_missing` status; the Pi keeps what it has until expiry |
| WhatsApp not running | Data goes stale; the as-of time shows it |
| WhatsApp update changes the schema | Schema gate stops the run, no deletes, one notice |
| Meaning of a column changes but passes the gate | Possible wrong senders or labels. Type allowlist, invariants and `dom-wa status` samples reduce it; not eliminated |
| Checkpoint during cloning | Detected and retried |
| Corrupt clone | `quick_check` fails, clone deleted, retry later |
| Pi unreachable, Mac asleep or off | Queue as above; catch-up covers the retention window only. Older messages are not sent |
| Relinked or restored store | Stable keys prevent duplicates; deletions held for one run |
| Chat cleared, many rows gone | Deletions are applied: dropping a cache is the safe direction |
| Long absence of the Mac | Dom reports stale data; the store empties by retention |
| Reader crash mid-run | Leftover clone removed at next start; manifest unchanged |
| Disk full, or Pi database busy | No ack, so nothing is lost; retried |
| Duplicate or replayed batch | Idempotent upserts, `seq` check |

## Testing

No real WhatsApp data, ever. A builder script writes synthetic databases with the tables above, in WAL mode, with
made-up names and JIDs that contain no digits, so the public-data scan stays clean. Fixture code is written fresh; the
projects cited are MIT-licensed references, not dependencies.

- Reader: only allowlisted chats appear anywhere in output, logs or manifest (seed canary strings in other chats);
  each kind of media yields references only; redaction; chat-kind refusal.
- Sync: insert, edit, delete, age-out, late history, duplicate stanza ids, rebuilt store, lost ack, replay.
- Snapshot: a writer process commits and checkpoints in a loop while the reader clones; every accepted clone passes
  `quick_check` and contains only whole transactions. Cloning sits behind a small interface so Linux CI copies instead.
- Schema gate: drop or retype each column, break each invariant, add an unknown type; content and deletes stay unsent.
- FDA binary: a test fails if the reader's import graph includes networking or subprocess modules.
- Pi: oversized and malformed batches, unapproved chat held, `off` and `forget`, expiry, backup and deletion-archive
  exclusion.
- Scopes: a canary in `whatsapp.db` never appears in any prompt outside the owner DM, in global search, memory files,
  knowledge facts, traces or transcripts; after the tool, no further tool is offered; outward actions need a card.
- Manual on the Mac: the spike below, FDA grant and removal, sleep and wake.

## Delivery slices

1. **Reader, offline.** `dom/whatsapp/` (snapshot, schema gate, extraction, sync, protocol), synthetic fixtures, the
   app bundle build and plists, and `dom-wa doctor` and a dry run. No network. **Gate:** the owner grants access and
   runs `doctor`, which prints table and column names, type-code counts and clone timings, never content or names. It
   also settles: clone reliability and size, the narrowest grant that works, how edits, deletions and disappearing
   chats appear (the owner can try each in a test chat), and whether the frozen bundle keeps a stable grant.
2. **Transport and store.** Shipper, `dom whatsapp-receive`, `whatsapp.db`, config, approval card, `/whatsapp`
   status, `off` and `forget`, retention, backup exclusion, setup guide.
3. **Dom uses it.** The tool, tool-free rule, `wa_seen`, trace and transcript handling, outward-card rule, chat hint,
   plan digest, privacy docs and changelog.

If the spike shows disappearing chats can be detected, they default to `activity` level in slice 1.

## 7. Open questions for the owner

1. Which chats, and is it fine to read groups whose members don't know? Should large groups be limited to `activity`?
2. Is raw text on the Pi acceptable, and is 14 days the right window?
3. May the current chat model provider see WhatsApp text, or should WhatsApp turns require a local or specific route?
4. Is SSH enough (LAN or your own VPN), or must catch-up work away from home with no VPN?
5. Should Dom be able to remember WhatsApp facts on its own? Proposed: no.
6. Digest inside the morning plan and evening wrap-up, or only when asked?
7. How should disappearing-message chats be treated? Proposed: don't add them until detection is proven.
8. Is detection of allowlist changes enough, or do you want the Keychain-sealed allowlist with an on-screen prompt?
9. Frozen Python bundle (proposed) or Swift? Is re-granting access after each reader upgrade acceptable?
10. Which macOS version is on that Mac, and does WhatsApp stay open there?

## Slice 1 as built

The open questions take the recommended answers, except packaging, which a security review changed:

| Question | Answer |
|---|---|
| 1. Which chats | None until the owner adds each one. `--level activity` is suggested for groups over 20 members |
| 2. Raw text, window | Raw text of allowed chats, 14 days |
| 3. Provider | The owner DM's chat route (slice 3) |
| 4. Reaching the Pi | SSH only (slice 2) |
| 5. Remembering on his own | No |
| 6. Digest in plans | Off by default (slice 3) |
| 7. Disappearing messages | Don't add those chats until detection is proven |
| 8. Allowlist changes | Detection only, once there is transport (slice 2) |
| 9. Packaging | One compiled Swift program; macOS access is granted again after an ad hoc rebuild |
| 10. macOS version | Settled by running `doctor` on that Mac |

**Why Swift, not the frozen Python bundle.** An ad hoc signature's designated requirement is the code hash, and a
frozen bundle's Python payload (its module archive and libraries, loaded with library validation switched off) can
be swapped in a copy without changing that hash. Other software running as the owner could then run its own Python
with the grant. The reader is now a single Swift executable linked only to system libraries, signed with the
hardened runtime and no entitlements, so library validation stays on and any change to a copy changes its code hash
or breaks its signature. A test build with the hardened runtime refused code injected with `DYLD_INSERT_LIBRARIES`;
the same build re-signed without it did not.

**Why in memory, not a clone.** A clone in the per-user temp folder could be opened, or swapped for a crafted
database, by any process of the owner's while the reader ran. The reader now reads the database and its `-wal` with
plain reads (no SQLite, no lock, no writes), checks the fingerprint before and after as before (retrying up to five
times), replays the log's committed frames the way SQLite's recovery does (salts and the checksum chain; a torn or
uncommitted tail is left out), and opens the image with `sqlite3_deserialize`, read-only, with
`SQLITE_DBCONFIG_DEFENSIVE` on, triggers, views, attached databases and untrusted schema functions off, and temporary
storage in memory. Databases over 4 GiB, or logs over 1 GiB, are refused rather than read. The `-shm` is never read.

Where else the build differs from the sections above:

- **The split.** The Swift reader does only what needs the grant: it reads the reader's own settings, takes the
  snapshot, runs the schema gate and answers `chats`, `doctor` and `dry-run` with names, codes and counts. It reads
  no message text out of SQLite (`dry-run` counts text with `typeof` and `length`). `dom-wa` stays in Python as the
  controller: setup, the allowlist, and formatting answers. Returning rows to Python would have put message text in a
  file any process of the owner's can request, so that waits for slice 2, together with extraction, redaction,
  the manifest, batches and acks, where the outbox puts text on disk by design anyway.
- **Setup checks the app's identity.** `dom-wa setup --code-hash` runs `codesign --verify --deep --strict`, compares
  the code hash the build printed, requires the hardened runtime and no entitlements, refuses links that lead out of
  the bundle, and requires root ownership with nothing writable by group or others. The build script builds in a
  private temporary folder and installs straight to `/Applications` with `sudo`, then checks the installed hash; it
  leaves nothing in `dist/`. It also fails when the program links anything outside `/usr/lib` and `/System/Library`,
  imports any symbol not in `mac/whatsapp-reader/imports.txt` (an exact list), or imports a banned one (networking,
  starting programs, copying files, `dlsym`/`dlopen`, looking up classes by name), even if listed. That is a tripwire
  that forces a review of new imports; the security boundary is the code hash.
- **The reader's folder is pinned.** It is opened once with `O_DIRECTORY|O_NOFOLLOW`, checked with `fstat`, and every
  file in it is reached with `openat`, `renameat` and `unlinkat`; the answer is written to a random `O_EXCL` name
  first and the lock file must be a plain file. A process that swaps the folder for a link after the check cannot
  make the reader create, replace or delete files anywhere else.
- The reader runs only when `dom-wa` asks. The ten-minute schedule, the outbox and the shipper arrive in slice 2.
- `dom-wa allow` takes the chat's id from `dom-wa chats`, not a list position, so no list of addresses is kept.
- `pause` and `resume` are the `enabled` line in the reader's `config.toml`.
- Rows whose `ZSTANZAID` or `ZMEMBERJID` is not text are skipped and counted, not a reason to fail the chat.
- `ContactsV2.sqlite` is not read.
- "Incoming group rows mostly resolve" is read as at least half.

**Accepted residual risk.** Any process running as the owner can leave a request and start the reader, so after the
grant it can get what `chats`, `doctor` and `dry-run` answer. Since it can also edit the allowlist, that is every
chat's name, kind, member count and last activity, and every chat's message counts and oldest and newest times.
None of it is message text. The owner keeps `enabled = false` outside testing and removes the grant afterwards.

Not yet verified on a real Mac: the grant (and whether the narrower "data from other apps" consent is enough), that a
changed copy gets no access, read timings, the build with a real certificate, and every assumption about WhatsApp's
schema. That is this slice's gate; the guide lists the owner's checks.

## Sources

- [whatsapp-reader][wr]: Mac reader (MIT): snapshot method, schema notes, type codes.
- [whatsapp-wrapper][ww]: Mac reader (MIT): paths, read-only opening, type names, captions.
- [msgvault][msgvault]: importer for the Apple schema (MIT): joins, quoted replies, change markers, store UUID.
- [WhatsApp-Chat-Exporter][kn]: iOS `ChatStorage.sqlite` exporter (MIT).
- [kacos2000 query][kac]: iOS forensic SQL. [Belkasoft][belka] and [Leahy Center][leahy]: forensic notes (older).
- SQLite: [URI filenames][uri], [backup API][backup].
- macOS: [Apple forum on command-line tools][fda-forum], [launchd and TCC][nunn], [wrapper attribution][tccw],
  Apple developer news [October 2][apple-oct] and [November 16, 2026][apple-nov].
- [WhatsApp terms of service](https://www.whatsapp.com/legal/terms-of-service).

[wr]: https://github.com/avivbr/whatsapp-reader
[ww]: https://github.com/kylevedder/whatsapp-wrapper
[msgvault]: https://github.com/kenn-io/msgvault/tree/main/internal/whatsapp
[kn]: https://github.com/KnugiHK/WhatsApp-Chat-Exporter/blob/main/Whatsapp_Chat_Exporter/ios_handler.py
[kac]: https://github.com/kacos2000/Queries/blob/master/WhatsApp_Chatstorage_sqlite.sql
[belka]: https://belkasoft.com/ios-whatsapp-forensics-with-belkasoft-x
[leahy]: https://leahycenterblog.champlain.edu/2015/04/08/mobile-device-apps-whatsapp/
[uri]: https://sqlite.org/uri.html
[backup]: https://sqlite.org/backup.html
[fda-forum]: https://developer.apple.com/forums/thread/756510
[nunn]: https://nunn.au/2023/11/28/tcc-launchd-woes
[tccw]: https://github.com/NousResearch/hermes-agent/issues/151710
[apple-oct]: https://developer.apple.com/news/?id=p6zjojqw
[apple-nov]: https://developer.apple.com/news/?id=oqng0zjk
