# Room style: Dom matches each group: design

Date: 2026-12-08. Status: proposal for the owner; docs only, no product code, and no data pulled. Checked against
`main` at 1c764759 (`dom/style.py`, `dom/eval_tone.py`, `dom/store/store.py` `style_lines` and `room_style`,
`dom/dispatch.py` `_compose_turn`, `dom/triage.py`, `dom/active_context/`). Stage 2 of the v0.10 scope.

## In short

Dom already measures how each chat texts (W1, `dom/style.py`): message length, one message or a burst, lowercase
starts, Singlish particles and laughs. One descriptive line goes into the turn note, and replies more than twice the
room's length are put back. What he doesn't see is a group's **emoji, slang, punctuation, pace and energy**, or **how
much of the talking he is doing**. Today a quiet group and a lively one get the same Dom, and nothing stops him from
taking a third of a five-person group's messages.

**Proposal.**
1. Measure more per group, in code, over a longer stretch than the last 50 messages.
2. Adapt three ways: a richer note line (it describes, never instructs), Dom's recent share and the group's energy
   in Jev's triage state, and one rule in code that holds him back when he is over his share and nobody asked him.
3. Judge it offline on the Mac, on a private test set pulled read-only from the real Dom's groups. Dom's replies are
   replayed on the home model, scored in code, and compared blind by a judge on the owner's Anthropic API (Sonnet or
   Haiku only).

## 1. Goals and non-goals

**Goals.**
- In each group, Dom's message length, emoji use, slang, casing and punctuation sit close to the group's own.
- He takes about his fair share of a group's messages, stays quiet in a two-person exchange that doesn't need him,
  and still always answers when he is addressed.
- His energy follows the room: brief when it is winding down, livelier when it is lively.
- A repeatable offline eval, so later changes to prompts, models or the window can be checked against real groups
  without touching a live bot.

**Non-goals.**
- Copying any one person. Every measure counts the whole group, never one sender (the rule `measure_room` already
  follows).
- The owner's DM and friends' DMs. They keep today's room line. A later stage may extend it.
- Timing of replies (how long Dom waits before answering) in this stage. It is measured, and adapted later only if
  the eval shows it matters (§5, PR R4).
- Learning new words from a group (see owner decision 4).

## 2. The test set

The owner approved a test set built from real group messages. It is **never pushed**, never put in the repo or the
notes repo, and lives only on the Mac.

### 2.1 Pulling it (read-only)

Two scripts in the repo; the data never is.

- **`scripts/room_set_export.py`** uses the standard library only, so it runs with the Pi's system Python and does
  not depend on which Dom release is installed there. It is fed over ssh, so nothing is copied to or written on the
  Pi:

  ```sh
  ssh <pi-alias> 'python3 - --home ~/dom/home --days 30' < scripts/room_set_export.py > "$set/raw.jsonl"
  ```

  It opens `state.db` with `file:…?mode=ro` (as `dom eval tone` does) and sets `PRAGMA query_only = 1`. It selects:
  - chats whose type is group or supergroup and that are approved (the groups Dom answers in);
  - messages from the last `--days` days that are not deleted, withdrawn (`pac_seen = 2`) or commands, and whose
    `visibility_scope` is not a private scope;
  - from each row: the chat id, a role (`human` or `dom`), the send time, the reply-to link, the text, and the media
    kind (sticker, GIF, photo, voice) without the file.

  Before a row leaves the Pi, the sender's Telegram id is replaced by a per-chat ordinal (`p1`, `p2`, …; Dom is
  `dom`). No names, usernames, people notes, memory, DMs or files are read. One query, a few seconds, not near the
  04:00 backup.
- **`scripts/room_set_pull.py`** (Mac) runs that command and writes the result into a dated folder (owner decision
  1, recommended `~/.local/share/dom-room-style/<date>/`) with mode 0600 inside a 0700 folder. It refuses a target
  that is inside a git work tree, inside iCloud Drive, or readable by other users. It writes a `manifest.json` (export
  time, schema version, row and chat counts, the file's SHA-256) and prints only counts.
- **Retention:** each eval round pulls fresh. A set older than 30 days is deleted by the pull script on its next run
  (owner decision 6).

### 2.2 What is in it

For each group: its messages of the last 30 days, oldest first. From those, the replay script picks **moments**:

| Kind | What it is | What it tests |
|---|---|---|
| Answered | A human message that Dom answered in reality | How a reply sounds |
| Member | A human message that another member answered | How a reply sounds, with a real member's reply to compare |
| Quiet | A message nobody answered within ten minutes | Whether Dom stays out |
| Addressed | A message that mentions Dom or replies to him | That he still answers (must be 100%) |

Up to 30 moments a group, picked at random with a fixed seed, so two runs on one set compare like with like.

## 3. Measuring style per group

`dom/style.py` stays the home of the pure measures (no I/O). It gains these, each over the group's human messages:

| Measure | Today | Added |
|---|---|---|
| Length | median characters, last 50 | also the 90th percentile |
| Bursts | share of one-message turns | messages per turn |
| Casing | share starting with a capital | (unchanged) |
| Punctuation | none | share ending in a full stop; question marks; "!!"; "..." |
| Emoji | none | share of messages with an emoji; emoji-only messages; the three most used emoji; sticker and GIF share |
| Slang | Singlish particles; "lol", skull | a fixed list of chat shorthand (`ngl`, `tbh`, `idk`, `rn`, `u`, `ur`, `pls`, `bro`, `sia`, `wah`, …) by family |
| Pace | none | messages per active hour; median gap inside a burst; share within a minute of the one before |
| Energy now | none | messages in the last 15 minutes against the group's usual 15 minutes when active: low, normal or high |
| Dom's share | none | Dom's share of the last 50 and of the last hour's messages, against a fair share of 1 / (people who spoke) |
| Dom's reach | none | the share of Dom's messages that someone replied to within ten minutes |

**Where it is measured.** A new module, `dom/room_style.py`, owns the profile. It reads the last 14 days (at most 300
human messages) with free functions over a connection, the way the ordering plan's store rule asks, and keeps each
group's profile in memory for ten minutes. Energy now and Dom's share are computed each turn from the window, which is
already in memory. With fewer than 15 human messages a group falls back to all groups, then to the measured baseline,
as `measure_room` does today. No migration.

The profile is derived: rebuilt from the messages when its ten minutes are up, never stored, and never edited by Dom
or by hand. That is the
pattern the Muse study (3 Dec) found works for per-group pages: a background pass keeps them, each fact traces back
to its source, and nothing written there needs curating.

`dom eval tone` prints the new rows, Dom against the room, so the owner can read the numbers on any Dom without the
test set.

## 4. How Dom adapts

### 4.1 The note line

`room_line` grows, and still only describes. It sits in the note's tail, after the cached prefix, so it costs no
cache:

> this room: short messages (about 25 characters), mostly one at a time, usually lowercase, emoji in about 1 in 5
> (😂 💀), says ngl and lah, rarely ends with a full stop, lively right now.

Each part appears only when the group differs from the baseline by a clear margin, so a plain group gets a short
line.

### 4.2 Jev's state

`triage.chat_state` gains one line for groups, from `room_style`:

> Dom sent 3 of the last 20 messages here; about 4 people are talking; the room is winding down.

Jev already decides reply, react or ignore from the window. With this line it can see when Dom is talking too much
and when a conversation is ending. No new question, so no new call.

### 4.3 The over-share rule (code)

In a group, when Dom is **not addressed** and his share of the last hour is more than 1.5 times his fair share, a
`reply` verdict counts only at confidence 0.85 or more. Below that, it becomes a reaction when Jev gave an emoji,
otherwise nothing. Being addressed always overrides it. The owner's "keep quiet here" directive (PAC `pace`) still
wins over everything. It lives in `room_style.py`, and dispatch calls it in one place, beside the existing quiet
directive check.

### 4.4 The gates

The length gate already uses the group's median. No new gate in this stage: a put-back costs a chat call. If the
eval shows a gap that the note line doesn't close (emoji in a group that never uses them, say), a later PR can add a
gate for that measure alone.

## 5. Judging

### 5.1 Replay

`scripts/room_replay.py` (repo) reads a test set and, for each moment, builds Dom's group prompt the way
`_compose_turn` does: the public `SOUL.md` from the Dev home, the window cut at that moment, and the turn note with
either today's room line (**A**) or the new one (**B**). It sends both to the **home model** (the home lab, no paid
calls) once each. For quiet and addressed moments it also runs triage for A and B, with B's extra state line and the
over-share rule.

Triage replay needs Jev, which is only on OpenRouter, and OpenRouter is for Dom's runtime calls only. About 200 Jev
calls per round cost under five cents, but they spend Dev's daily budget (owner decision 5).

### 5.2 Scores in code (no model)

For A and B, per group: the median reply length over the group's median; emoji share against the group's; slang
families used that the group uses, and ones it doesn't; lowercase starts; full stops; bubbles per reply. For quiet
moments, how often Dom would speak. For addressed moments, how often he answers.

### 5.3 The judge

On the owner's Anthropic API only, with **Haiku 5.5** for every pair and **Sonnet 5.5** on a random fifth as an
audit. Never Opus or Fable. The ordering plan's shared judge client (§8, item 3) is used: one helper for room style,
cross-chat step 2 and inner life. It enforces the model list and a spend cap per run (default $2).

- **The key** is read into the process environment at run time and never written to disk, a file, a log or shell
  history.
- **What the judge sees:** the group's last 15 messages before the moment, with senders as `p1`, `p2`, links, usernames,
  phone numbers and e-mail addresses masked, then two replies in random order. It answers: which reply belongs in
  this group (length, tone, emoji, slang, energy); is either one out of place (too long, too formal, too eager); and
  a fit score from 1 to 5 for each.
- **Calibration:** on member moments, a third hidden candidate is the real member's reply. If the judge rates it
  below 4 more than 30% of the time, the round is void: the judge, not Dom, is off.
- Results stay in the test set's folder: numbers by default, and a page of pairs for the owner's own blind look (like
  `dom eval pairs`) only on request.

### 5.4 Pass bar

B ships when, on one fresh set:
- B wins at least 60% of the judged pairs overall and loses in no group that has 20 or more moments;
- B's median length ratio is within 1.5 and its emoji share within 10 points of each group's;
- at quiet moments B speaks at most half as often as A;
- at addressed moments B answers 100%.

## 6. PR plan

| PR | What | Tests | Dev check |
|---|---|---|---|
| **R1** Measures | The new measures in `style.py`; `dom eval tone` prints them. No behaviour change. | Each measure on fixed fixtures: emoji and ZWJ sequences, slang families, bursts, energy windows, a group below the minimum, Dom's share with Dom absent. | `dom eval tone` on Dev's home prints the new rows. |
| **R2** Test set and eval | The export, pull, replay and judge scripts. No product change. | The export on a synthetic database: only approved groups, no private scopes, no withdrawn rows, ordinals instead of ids, nothing written to the source. The pull refuses a git work tree, iCloud Drive and a world-readable folder. The judge client refuses Opus and Fable, stops at the cap, and never logs the key. | None on Dev. The first real pull and eval round, with the owner's OK on the day. |
| **R3** Adapt | `room_style.py`, the longer note line, the Jev state line, the over-share rule. | The note line for a plain and an unusual group; the Jev state line; the over-share rule's thresholds; addressed always answers; the PAC quiet directive still wins. | In a Dev test group, the owner and a second account chat without addressing Dom for ten minutes: Dom mostly stays out, answers when named, and the note line in the turn log matches the group. Then an eval round (§5) on a fresh set. |
| **R4** Pace (later) | Reply timing per group, only if R3's round shows timing matters. | | |

R3 merges after step 5 of the ordering plan.

## 7. Risks

| Risk | What limits it |
|---|---|
| Real group text leaves the Mac for the judge. | Only 15-message excerpts, senders as ordinals, links and contact details masked, on the owner's own Anthropic account. Names inside the text itself are not masked (owner decision 3). |
| The test set leaks. | Outside every repo and iCloud, 0600 files in a 0700 folder; the pull refuses unsafe targets; 30-day deletion; the repo's public-data check before every push. |
| Dom becomes a caricature of a group (every bubble full of "lah" and skulls). | The line describes and never instructs; the judge's "out of place" question; the calibration with real replies. |
| Dom goes too quiet. | Addressed always answers; the over-share rule only raises a threshold; the quiet-moments score is a ceiling, and the addressed score must stay at 100%. |
| A small or new group has no profile. | The fallback to all groups, then the baseline, as today. |
| Reading the live database on the Pi. | Read-only open, `query_only`, one query, nowhere near the backup. |

## 8. Files other tracks own

| File | Other track | Note |
|---|---|---|
| `dispatch.py` | Cross-chat 1 and 2, side threads A, adaptive effort | One call beside the quiet-directive check; the room line call already exists. Rebase after step 5. |
| `triage.py` | Adaptive effort, cross-chat 1b | One line in `chat_state` for groups. Adaptive effort adds a question to the same call; whichever merges second rebases. |
| `style.py`, `eval_tone.py` | not in the ordering plan's table | W1 code. No open PR touches them today. |
| The shared judge client | Cross-chat 2, inner life | Ordering plan §8, item 3: written once, by whichever of the three starts first. |

## 9. Owner decisions

1. **Where the test set lives on the Mac.** *Recommendation:* `~/.local/share/dom-room-style/`, 0700, outside iCloud,
   and excluded from Time Machine (`tmutil addexclusion`, run once with your OK).
2. **Which groups.** *Recommendation:* every approved group with at least 200 human messages in the last 30 days.
   You can name any group to leave out, and it is never pulled.
3. **What the judge may see.** *Recommendation:* 15-message excerpts with senders as ordinals and links and contact
   details masked, on your Anthropic account. Haiku for every pair, Sonnet on a fifth. Names written inside messages
   stay; masking them reliably would need a names list from the people notes, which the export should not read.
4. **Slang.** *Recommendation:* fixed lists in code (shorthand and particles by family), not words learned from each
   group. A learned list would pick up names, places and in-jokes, and put them in every turn note.
5. **Jev in the replay.** *Recommendation:* allow about 200 Jev calls a round on Dev's OpenRouter key, with a hard cap
   in the script, and never during one of your Dev test sittings. Without it, quiet moments can be scored only with
   the code rule.
6. **Keeping the set.** *Recommendation:* 30 days, then deleted; each eval round pulls a fresh one.
7. **The over-share rule.** *Recommendation:* 1.5 times a fair share in the last hour, overridden whenever Dom is
   addressed. Start there and tune from the quiet-moment scores.
