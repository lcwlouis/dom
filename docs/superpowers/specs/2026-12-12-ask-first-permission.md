# K2: the "Ask first" permission

Date: 2026-12-12. Status: technical design for review; docs only, no product code. Checked against `main` at
e5cf7f6d. The files it relies on are `dom/review.py`, `dom/desktop/permissions.py`, `dom/store/credentials.py`,
`dom/web/model_settings.py`, `dom/web/api_access.py`, `dom/openers.py`, `dom/cross_chat.py`, `dom/proposals.py` and
`dom/config.py`.

This is board item i129. It comes from the redesign release plan (dom-notes
`plans/2026-12-12-redesign-release.md`, sections "K1 and K2" and "E. Settings and cost"). That plan wants Settings to
offer three values per capability, **Off**, **Ask first** and **Allow**, and wants "Ask first" to have real server
enforcement before the option is shown. It builds on G1 (approval integrity, `dom/review.py`), which is merged.

Revised after a fact-check of every file:line reference. PR 1 (the desktop and Google hardening, §5 and §9.2) is
already being built, on `t3/never-beats-old-cards`. This doc states the behaviour that PR has to deliver; the
implementation details belong to that PR.

## Owner summary (one page)

**What you get.** Settings shows one control per capability, with only the values that capability really supports.
"Ask first" means Dom stops before acting and sends you a card in your DM. The card shows exactly what he will do.
Nothing happens unless you tap Approve, and an approval covers only that one action, as shown.

**Most of this already exists.** Dom already asks first in four ways. K2 builds on the first two:

- **Desktop and Google actions.** Each of 19 kinds (calendar changes, Gmail drafts, Docs and Sheets, bookings, site
  visits, logins, downloads, uploads, background desktop work, build nights, guest desktops, typing a saved secret)
  is already Ask, Allow or Never on the Access page.
- **Durable approval cards.** Memory edits, messages to other chats, held desktop tasks and new jobs already wait
  on an Approve card that survives a restart.
- **Secret requests.** A one-time link to a form, so the value never passes through a chat (`dom/secrets.py`).
- **T3 send confirmations.** A Send or Cancel card before Dom posts into a coding thread (`dom/t3/tools.py:206-233`).

The last two aren't Settings capabilities, and K2 leaves them as they are (§9.3).

K2 puts those under the new Settings control, closes four gaps in them, and adds one new Ask first:

| # | Change | Example |
|---|---|---|
| 1 | **Openers in groups and friends' DMs get Ask first.** Dom drafts his first message and sends you a card. It goes out only if you approve within 2 hours and nobody has written there since. Each card uses up that chat's opener for the day, and opener cards never take the places your own drafts for other chats need. | "Board game night" has been quiet for 5 hours. You get a card: *Start a conversation in "Board game night": "did anyone finish that campaign?"* You tap Approve and it goes out. If someone writes there first, it doesn't. |
| 2 | **Setting a desktop or Google kind to Never cancels its open cards** (PR 1, in progress). | A "Create a Doc" card is open. You set Docs to Never in Settings. The card turns to Cancelled and the Doc is never made. Today the card still works. |
| 3 | **An approval can't beat a Never by a few milliseconds.** The claim and the Never check happen in one transaction. | |
| 4 | **Dom tells you when a restart expired your cards.** | "Dom restarted, so 2 approval cards expired before you answered. Nothing ran." Today the cards say Expired, but nothing appears in your DM's history. |
| 5 | **Settings writes are revisioned**, like today's switches. | Two tabs open: the second save is refused with "changed since you looked" instead of overwriting. |

**What does not change.** Allow and Off behave as they do now. Web search, replies, media in replies, scheduled
jobs, plugins and model routes get no Ask first (§1 says why). The flag is off by default: until it is turned on,
Settings shows only Off and Allow for openers.

**Nothing new in the database.** No migration. Rolling back to an earlier release (the release after 0.11.0, or
0.11.0 itself) turns an "Ask first" opener into "Off", never "Allow" (§7.2).

## 1. Which capabilities support Ask first

A capability supports Ask first only when all four of these hold:

1. **It has an effect someone else sees.** Examples: a message in another chat, a calendar event with guests, a page
   visit from the sandbox. Asking before a read-only step only adds friction.
2. **It is not on a reply's critical path.** A card takes minutes to answer. Holding a reply for that long breaks the
   chat. Every ask is answered off the reply path (§3.3).
3. **What will happen can be shown exactly**, on a card that fits Telegram or, when it doesn't fit, on the
   dashboard. An approval has to bind to something.
4. **Asking you is not pointless.** For example, Dom never asks before messaging *your own* DM.

### 1.1 The verdict for each capability

**Already three-state.** These are the desktop action policies (`dom/desktop/permissions.py:31-35`, defaults at
`:73-93`). Settings renders them. K2 closes the gaps listed in §5.

| Capability (Settings label) | Values | Engine | Why |
|---|---|---|---|
| Calendar: add, move, delete an event (`calendar_add`, `calendar_move`, `calendar_delete`) | Off, Ask first, Allow | `run_governed` (`permissions.py:802`) from `_govern` (`dom/google_tools.py:329`) | Guests get emails. An event with guests asks whatever the policy (`always_ask`). |
| Create a Dom calendar (`calendar_create`) | Off, Ask first | same | Always asked (`ASK_EVERY_TIME`, `permissions.py:55`) |
| Gmail draft, Docs, Sheets (`gmail_draft`, `doc_*`, `sheet_*`) | Off, Ask first, Allow | `_govern` in `google_tools.py` and `dom/google_files.py:428-511` | Writes to your Google account |
| Confirm a booking (`booking_confirm`) | Off, Ask first, Allow | `run_governed` from `dom/booking.py:539` | A friend's time is booked. The card offers no Allow always (`NO_ALLOW_ALWAYS`). |
| Background desktop work (`background_work`) | Off, Ask first, Allow | `request_approval` (`permissions.py:553`) from `dom/selfwork.py:809` | Dom's own work, not yours |
| Build nights (`build_night`) | Off, Ask first | same | Always asked (owner decision, 6 Dec) |
| Guest desktop (`guest_desktop`) | Off, Ask first | `request_approval` from `dom/guest_desktop.py:388` | Always asked |
| Site visits, saved logins, downloads, uploads (`visit_site`, `fill_login`, `download`, `upload`) | Off, Ask first, Allow, plus per-site rules on Access | `_check_permission` (`dom/desktop/worker.py:2202`) | Steps of a running desktop task. In a task for a group or a friend, Ask first works as Off: you aren't there to answer, so no card is sent and the step is refused (`worker.py:2220-2221`). |
| Type a saved secret (`type_secret`) | Off, Ask first | same, plus allowances (`dom/allowances.py`) | Its lasting yes is one secret on one site, never a policy |

**Mapped, no new enforcement.** Each of these boolean switches already means one of the three values. Settings
shows the right word for it.

| Capability | Values | Why |
|---|---|---|
| Let Dom edit his own memory (`memory_self_edit`, `model_settings.py:1030`) | Off, Ask first | On already means "proposes each change; nothing changes until you approve". There is no Allow: an unreviewed write to his notes is not offered. |
| Messages to other chats (`cross_chat_auto_send`, `model_settings.py:1032`) | Ask first, "Undo window" | Off (`false`) means every message waits for your Approve, and `/relay` is refused (`cross_chat.py:529-530`), so it is Ask first. On is not a plain Allow, so Settings doesn't call it that: a draft Dom writes while answering you in your DM goes out after an undo window, and `/relay` works, but a card is still needed after outside content was read, when the leak score is raised or missing, and for drafts Dom starts elsewhere (`config.py:1556`). There is no Off here. The between-chats modes and `mind_rules` keep their own controls (`dom/mind.py:117`). |

**New in K2.**

| Capability | Values | Why |
|---|---|---|
| Start conversations in groups (`openers_groups`, `model_settings.py:1050`) | Off, Ask first, Allow | Other people read it. It is never on a reply path, and the words can be shown exactly. |
| Start conversations in friends' DMs (`openers_friends`, `:1052`) | Off, Ask first, Allow | same |

**Not supported.** These keep Off and Allow only. Each needs a reason, so here they are:

| Capability | Why not |
|---|---|
| Web search (a model route, not a switch) | Read-only, and inside the reply |
| Start conversations in your DM (`openers`) | It would ask you whether to message you |
| Assistant mode, private replies in groups, other bots' media, the shared folder, the leak check | On the reply path, inbound only, or a safety check. Asking adds nothing. |
| Voice notes, round videos, photos, special videos (`studio_*`) | Part of a reply. A card would hold the reply, or send media long after the moment. |
| Profile photo follows the preset (`studio_profile`) | Everyone sees it, so it qualifies, but the card needs an image. Deferred (§10, Q3). |
| Scheduled jobs (`jobs`) | Each job is approved, wording and queries included, when it is made (`approve_job_proposal`). A run only messages you. |
| Plugin pitches (`plugin_pitches`) | A pitch already asks you. Nothing is built until you tap Build it. |
| Plugin tool calls | Inside the reply. Each plugin version is already approved by hash, and a network plugin's arguments are leak-checked (`dom/plugins/tools.py:184`). Deferred (§10, Q4). |
| Subscription agents (`acp_*`) | Model routes, not actions |
| Desktop tasks you ask for (`start_desktop_task`) | You just asked for it. A task asked for after outside content was read already waits on a card (`_hold_desktop_task`, `dom/tools.py:893`). |
| Plugin page posts (`_post`, `dom/web/plugin_pages.py:506`, sends at `:517`) | A person in that chat taps Post on a page you approved and shared, and the photo or file goes into their own chat. It is their action, not Dom's, and a card would hold their tap for minutes. Each post is already recorded in your activity (`:524`). |
| Sharing a plugin page (`share_plugin_page`, `_share_page` at `dom/plugins/tools.py:122`, posts at `:145`) | Posts an Open button in the chat Dom is answering, as part of that reply, for a plugin you already approved |
| T3 Code (`dom/t3/`) | Your DM only, and every send into a coding thread already waits on its own Send card (`dom/t3/tools.py:206-233`) |
| The `files` tool (`OWNER_FILES_TOOL`, `dom/files_tools.py:96`) | Your DM only. It works on the shared workspace and sends nothing to anyone else. |

## 2. What an approval covers

An approval covers **one action with fixed parameters**, identified by a G1 revision. It is never a lasting yes. The
only lasting yes is a setting change or an allowance: Allow always on a desktop or Google card, or a new allowance.
Each is recorded as its own owner event, exactly as today. K2's new cards offer Approve and Reject only.

### 2.1 Desktop and Google asks (the live engine)

- **The row is the request.** Each ask files a row in `desktop_permission_history` with `action`, `site`, `detail`,
  `task_id` or `self_task_id`, and `created_at` (`dom/store/credentials.py:262`). Once filed, those columns are
  never rewritten.
- **The revision.** `permission_revision` (`dom/review.py:93`) hashes them. The dashboard sends it back.
  `decide_desktop_permission_request` checks it inside the claim's transaction (`credentials.py:304-328`).
- **Telegram buttons.** They carry a 20-hex per-request token, checked against its hash (`permissions.py:241`,
  `:731`). The row never changes, so the token names exactly what was shown. This is G1's rule for rows that are
  never rewritten (`review.py:88-90`).
- **What runs.** The `perform` closure is built when Dom asks, with the exact arguments.
  - For Google: the event, recipients and text the card's `detail` lists, plus a `Ticket` that binds the switch
    epoch and the connection (`dom/google.py:581-598`).
  - For a desktop step: the canonical site and the step that waits.
  An approval runs that closure once and nothing else. A second call, even an identical one, asks again.

### 2.2 Opener asks (the durable engine)

- **The card.** The composed opener is filed as a cross-chat item awaiting approval, through a new
  `CrossChat.file_opener` beside `_file` (`dom/cross_chat.py:461`). It gets a `cross_chat` proposal card. Its
  `source_chat_id` is the owner's chat, because the store files a card only from the owner's chat, or for a
  follow-up (`store/proposals.py:262-271`). In effect, Dom brings the draft to you.
- **The revision.** `proposal_revision` (`review.py:56-76`) already hashes the proposal's kind, title and body, and
  the queued delivery itself: kind, source chat, target chat and the exact text.
- **The claim.** Approve carries that revision on the button (`prop:yes:<public id>:<revision>`,
  `dom/proposals.py:238`). The store checks it in the claim's transaction (`check_proposal`, `review.py:79`).
- **What goes out.** The item's stored text, to its stored chat, once. Delivery claims the row `queued → sending`
  before it sends (`cross_chat.py:1043-1045`). A crash mid-send drops the row with "may not have been sent" and never
  re-sends it (`cross_chat.py:627-629`).
- **The anchor.** The body also records `opener: {"scope", "anchor_msg_id"}`. `anchor_msg_id` is the chat's latest
  message when the opener was composed. Delivery refuses if any message has arrived since (§3.2), so "start a
  conversation" can't land in the middle of one.

## 3. Expiry, rejection, revocation, and what Dom does while waiting

Each of these ends an ask, and none of them runs the action.

### 3.1 Desktop and Google (unchanged except where marked)

| Event | What happens |
|---|---|
| **Expiry** | `APPROVAL_TIMEOUT` is 15 minutes (`permissions.py:67`). A desktop step waits for the task's handoff time. Self work waits until the task's own expiry (`selfwork.py:806`). After the wait, `_expire_or_committed` (`:625`) expires the row unless a decision committed first. A committed decision stands: the waiter is woken before any network work (`:771-775`). |
| **Rejection** | Status `rejected`, card settled. Google records "…was rejected; nothing changed" in the DM history (`:870-874`). |
| **Revocation, switch** | A Google switch turned off cancels its open cards (`google.py:282-289`). |
| **Revocation, policy (PR 1, in progress; §5)** | When the effective policy for a card becomes Never, the card is cancelled, and the claim refuses under Never. |
| **While waiting** | Google and bookings return at once with "Asked the owner to approve: … Nothing has happened yet" (`:851-855`). The wait runs in a spawned task, so the reply is never held. A desktop task for you shows `waiting_owner`, and its step limit pauses (`worker.py:2240-2263`). That is the desktop worker's own task, not the chat path. A task for a group or a friend never waits: there Ask first is refused at once, as Off. |

### 3.2 Opener asks (new)

| Event | What happens |
|---|---|
| **Expiry** | The cross-chat card lifetime, 2 hours (`CARD_LIFETIME`, `cross_chat.py:37`). Approval checks `proposals.created_at` (`proposals.py:1292`). Delivery checks `card_created_at or created_at` (`expired()`, `cross_chat.py:603-605`), where `card_created_at` is that same proposal's `created_at` (`store/proposals.py:465`, `:504`). The card and the item are written in one transaction (`create_cross_chat_card`, `store/proposals.py:248`), so both clocks start at filing. **The effective lifetime is 2 hours from filing, for approval and for delivery.** An approval in the last seconds whose delivery runs after the 2 hours is reported as approved, then "Not sent: expired". |
| **Rejection** | The item is dropped with reason `refused` (`cross_chat.py:567`). Nothing is sent. |
| **The chat moved on (new)** | At delivery, `authorize_message` (`cross_chat.py:1052`) refuses when the target's latest message is not the anchor. Outcome: "Not sent: the chat moved on". |
| **Revocation (new)** | `authorize_message` also refuses when `access.level(config, cap)` is no longer `ask` or `allow`. The switch's write also drops waiting items (§5). |
| **While waiting** | Nothing is said in the group or the friend's DM, since nothing was sent there. Your DM gets the card and nothing else. Dom does not mention it in chat. |
| **Throttles** | See §3.4. |

### 3.3 Locks and the reply path

- **No store transaction spans a network call.** Each claim is a short SQLite transaction: compare, then update.
  The action runs after the claim commits. Approval and delivery are reported separately, as G1 requires.
- **One leak check, before the chat's slot.** The opener's leak check stays where it is: `dispatch._hold_for_leak_check`
  in `_maybe` (`openers.py:287`), for groups and friends' DMs alike, outside the dispatch slot. If it holds, nothing is
  filed, as today.
  - `_file` scores only groups, relays, undo sends and news (`cross_chat.py:474-475`), so it would skip a friend's DM.
    For a group, it would call Jev a second time on the same words.
  - `file_opener` therefore never scores. It runs only the local private-text check
    (`check_local_private_text`, as `_file` does at `cross_chat.py:472`), and records `leak_checked: true` in the body.
  - The card's line says "Leak check passed" rather than a score, because `_hold_for_leak_check` answers held or not
    held, not a number.

  After filing, `_maybe` returns without entering `_dispatch_slot` (`:291`): nothing is sent to that chat.
- **One existing slot is held over a network call.** The cross-chat worker holds the owner's chat slot only while it
  sends the card itself (`cross_chat.py:1016-1024`), as it does for every cross-chat card today. K2 adds no lock of
  its own.

### 3.4 Opener throttles and their own budget

**Today's throttles count a send, not an ask.** Under Allow, the opener throttles are:

| Throttle | Where |
|---|---|
| `LAST_ATTEMPT`, one attempt per chat per 3 h (`ATTEMPT_SPACING`) | `openers.py:27`, checked at `:188-189`, written at `:202` |
| The message-key guard: no new opener until someone writes after Dom's last one | `openers.py:195` |
| `SENT_COUNT` against `openers.max_per_day` | `on_sent`, `openers.py:331-342` |
| `STARTED` against `between_chats.daily_budget` | `on_sent`, `openers.py:331-342` |

`mark_attempt` (`openers.py:129`) only sets a local flag for the scan loop. Under Ask first nothing is sent, so
`on_sent` never runs. With today's code, only `LAST_ATTEMPT` would advance, and a dead chat would get a new card every
3 hours.

**Under Ask first, filing a card writes the counters itself.** In one `kv_set_many`, right after the card is filed,
before `_maybe` returns:

- the message key, set to the anchor message, so there is no new ask for that chat until someone writes there;
- `SENT_COUNT` + 1 for that chat's day;
- `STARTED` + 1 for the day.

So a card uses up the opener and the budget whether you approve it or not. That is the conservative choice: a
rejected or expired card must not free a slot for another one the same day. Delivery after your Approve writes
nothing more, so nothing is counted twice.

**Opener cards don't crowd out your drafts.** The store allows 3 waiting cross-chat cards and 10 sends a day, shared
by every cross-chat card (`_card_limit`, `store/proposals.py:233-242`). An opener card would take places your own
drafts need. So opener cards get their own budget:

- **At most one opener card waits at a time, across all chats.** `file_opener` checks this in the transaction that
  files it.
- **`_card_limit` and `_cross_chat_send_count` leave opener items out.** They are told apart by the `opener` key in their
  proposal's body (`json_extract(body_json, '$.opener') IS NULL`; the send count joins `cross_chat` to its proposal). No schema change is needed. Openers keep their own
  limits (`max_per_day`, `between_chats.daily_budget`).
- **Yield.** If your drafts already fill the 3 places, `file_opener` doesn't file, and records the attempt.

**When filing fails, nothing is sent and the attempt still counts.**

| Failure | Result |
|---|---|
| `CrossChatFull` (`store/proposals.py:277`), the yield above | Logged to the turn log; nothing is sent |
| `ValueError` from the private-text check (`cross_chat.py:472`) | Logged to the turn log; nothing is sent |
| The chat is no longer approved (`store/proposals.py:274`) | Logged to the turn log; nothing is sent |

In every case `LAST_ATTEMPT` was already written (`:202`). None of these counts against the day's budget.

## 4. Restart safety

**Live asks** (desktop and Google) can't outlive the process. What they would resume, a waiting closure or a
running desktop step, dies with it.

- **What happens today.** At start, `expire_pending` (`dom/cli.py:386`, `permissions.py:995`) expires every
  pending row and settles its card as Expired. `decide` refuses a Google approval that has no live waiter
  (`permissions.py:751-757`). The desktop worker fails in-flight tasks at recovery (`worker.py:864`). A self-work
  task with no stored approval asks again on its next tick (`selfwork.py:804`, approval key `:823`).
- **New: tell the owner** (PR 1, in progress). At start, one owner event counts what expired: "Dom restarted, so
  N approval cards expired before you answered. Nothing ran." It reaches both your DM history and Dom's context.
  Today the Google path only records outcomes from its spawned task, which the restart killed.
  - **Desktop and Google cards** (`expire_pending`, `cli.py:386`) are counted.
  - **Secret requests** (`secret_requests.expire_pending`, `cli.py:387`) are counted too: their links stop working at
    the same moment.
  - **T3 send confirmations are not counted.** They live only in memory (`self.pending`, `dom/t3/tools.py:214`), so
    there is nothing to count at start. A tap after a restart already answers "That confirmation is no longer
    valid; ask Dom again" and is audited as stale (`:326-332`). Nothing runs.

**Durable asks** (openers, and every other proposal card) survive a restart. A restart never approves anything.

- **What `reconcile` does** (`cross_chat.py:623`):
  - an item left `awaiting_approval` stays waiting, with its card still live in Telegram and on the dashboard;
  - one past its lifetime is dropped as expired;
  - one left `sending` is dropped as "may not have been sent".
- **What runs after a restart.** Only your tap, and delivery then re-checks everything in §3.2.

**Never auto-execute.** No code path turns a pending ask into an approval. The only writers of an approved status
are the decide paths, and they are reached from a button or a dashboard decision. Switching from Ask first to Allow
leaves open cards waiting for your tap; it does not approve them. Tests pin this (§9).

## 5. Switching to Off

Turning a capability Off invalidates every ask that no longer fits it. Each case has two layers: the write cancels
what is waiting, and execution re-checks in case one was missed.

| Capability | On the write | At execution |
|---|---|---|
| Desktop or Google kind, or a site rule, set to Never (PR 1, in progress) | Every open card whose **effective** policy is now Never is cancelled. Effective means what `resolve()` answers (`permissions.py:355-366`): for a site-scoped kind with a site, a site rule decides first, and the kind's policy applies only when that site has no rule. So setting `visit_site` to Never doesn't cancel a card for a site whose rule says Allow or Ask, and a site rule set to Never cancels only that site's cards. Today `cancel_pending` (`permissions.py:927`) filters by kind only. It needs a filter that keeps only the cards whose effective policy is Never, which is how PR 1 is scoped. | The claim refuses an allowed status when the effective policy is Never, with the same precedence, inside the `UPDATE`'s transaction in `decide_desktop_permission_request`, so it is atomic with the claim. A reject still settles. `_ask_then_perform` asks `resolve()` again just before `perform` (`permissions.py:882`). This closes the gap between the claim and the run, as the Google ticket guard does for switches. |
| Opener switch set to Off (new) | The level write's `after` hook drops that scope's waiting opener items (`awaiting_approval → dropped`, reason `switched off`) and settles their cards. | `authorize_message` refuses (§3.2). |
| Memory self-edit Off | Cards stay pending | `_apply` refuses while it is off, and the same card works again once it's back on (`proposals.py:1409-1410`). Existing behaviour. |
| Google switch off | `google.py:282-289` | `permits(ticket)` (`google.py:590`). Existing behaviour. |

Moving from Allow to Ask first, or from Ask first to Allow, never cancels anything. Nothing was waiting in the first
case. In the second, the open cards wait for you.

## 6. Enforcement at the point of execution

### 6.1 One gate per engine

**Config-backed levels** go through a new `dom/access.py`:

```python
Level = Literal["off", "ask", "allow"]
AskFirst = Literal["openers_groups", "openers_friends"]

def level(config: Config, capability: AskFirst) -> Level:
    """Allow when the switch is on. Ask when it is off, the flag is on and [ask_first] names it. Off otherwise."""
```

It is the only reader of `config.ask_first`. It has no I/O, so a hot loop can call it.

**Desktop and Google policies** stay with `DesktopPermissions.resolve` (`permissions.py:355`), which every governed
action already calls.

The storage encoding (§7.2) gives the important property: **any code that reads the raw switch fails closed**.
Under Ask first, `config.openers.groups` is `false`. A sender that was missed, or one written later that reads the
switch directly, sees Off, never Allow.

### 6.2 Call sites, found by grep

Openers in groups and friends' DMs are the new gate. The direct readers of the switches are listed below. All of
them change to `access.level`:

| Site | Use |
|---|---|
| `dom/openers.py:90` (`_enabled`) | Whether this chat's openers are on. Read before composing and before each bubble, through `_still_on` (`:76`). |
| `dom/openers.py:97`, `:104` (`maybe`) | Whether to scan groups and friends at all |
| `dom/openers.py:108` (`opener_candidates(groups=…, friends=…)`) | Which chats to scan |
| `dom/openers.py:287` → `:291` (`_maybe`) | The branch point. The leak check at `:287` runs for both levels. After it, under `ask`, file through `cross_chat.file_opener(...)`, write the throttles (§3.4) and return. Under `allow`, the send happens as today. |

Other paths that message a group or a friend unprompted were checked and are governed elsewhere. K2 changes none of
them:

- cross-chat drafts and `/relay` (`cross_chat_auto_send`, cards, `mind_rules`);
- follow-ups, pings and passing news on (`between_chats` modes and `mind_rules`);
- bookings (`booking_confirm`);
- guest desktop reports (`guest_desktop`).

The search that found them, `grep -rln "executor.perform(\|executor.send_text(\|bot.send_message("`, lists 13
files besides `dom/telegram/executor.py`. Direct media senders (`bot.send_photo`, `bot.send_document` and the like)
add `dom/web/plugin_pages.py`, `dom/proposals.py`, `dom/selfwork.py`, `dom/telegram/owner.py`, `dom/tools.py`,
`dom/guest_desktop.py`, `dom/lifecycle.py` and `dom/talk.py`. Each of those either messages only your DM, answers in
the chat being replied to, or is listed under "Not supported" (§1.1). That is a manual review of a grep, not a proof.
The tests in §6.3 guard only the opener switches and the governed desktop and Google actions.

**Desktop and Google governed sites** (unchanged, listed for the test):

- `google_tools.py:329` `_govern`, called at `google_tools.py:572`, `:640`, `:691`, `:720`, `:902` (calendar,
  Gmail) and `google_files.py:428`, `:458`, `:476`, `:511` (Docs, Sheets);
- `booking.py:464`, `:539`;
- `selfwork.py:475`, `:556`, `:778`, `:792`, `:809`, `:904`;
- `guest_desktop.py:104`, `:245`, `:305`, `:388`;
- `desktop/worker.py:1327`, `:1561`, `:2174`, `:2212` (`_check_permission`), `:2641`, `:2807`.

**By entry point.**

- **Chat tools:** Google, bookings, desktop steps.
- **Scheduled jobs:** none. A job can only search and message your DM.
- **Self-directed work:** `background_work`, `build_night`, and the desktop steps inside it.
- **Plugins:** none. A plugin call reaches no governed action, and a build runs as a desktop task whose steps go
  through `_check_permission`.
- **Desktop:** the step checks.

### 6.3 How a missed site is caught

1. **Fail closed by encoding** (§7.2): a missed reader of the raw switch sees Off.
2. **`tests/test_access_call_sites.py`, an AST scan of `dom/`:**
   - only `dom/access.py` reads `.ask_first`;
   - no module except `dom/config.py`, `dom/access.py` and `dom/web/model_settings.py` reads `.openers.groups` or
     `.openers.friends`.

   A new reader fails the test and has to choose the gate.
3. **`tests/test_governed_actions.py`:**
   - pins the list in §6.2 as `(file, function, action)` triples;
   - scans only calls to `run_governed`, `request_approval` and `resolve` whose receiver is `desktop_permissions`
     (`app.desktop_permissions.…`, `self.app.desktop_permissions.…`) or a local `perms` assigned from it, plus
     `self._check_permission` in `dom/desktop/worker.py`. This excludes the chat-approval gate's own
     `request_approval` (`dom/telegram/handlers.py:867`, `:1846`) and every `Path.resolve` or `store.resolve`;
   - fails on a call site that isn't listed;
   - checks that every `DesktopAction` (`permissions.py:31`) has at least one governed site.

   The `DesktopAction` Literal already makes an unknown action a type error.

## 7. Data model, migrations, API and card format

### 7.1 Data model

There is no new table and no migration.

| What | Where |
|---|---|
| Opener levels | `config.toml` (§7.2) |
| Opener asks | The existing `cross_chat` and `proposals` rows. Their body gains an `opener` object, which needs no schema change. |
| Desktop and Google levels | `desktop_action_policies` and `desktop_site_permissions` (migration 0033), as today |
| Their asks | `desktop_permission_history`, as today |

### 7.2 The config encoding, and why it is rollback-safe

```toml
[openers]
groups = false          # true = Allow. false = Off, or Ask first when [ask_first] names it.

[ask_first]
enabled = false         # the rollout flag (§9.2)
openers_groups = true
openers_friends = false
```

**The model.** A new `AskFirstConfig` with `enabled: bool = False` and one `bool = False` per `AskFirst` id. Like
`OpenersConfig` (`dom/config.py:207`), `Config` ignores unknown keys (`:1490`, no `extra="forbid"`).

**Rolling back to an earlier release** (the release after 0.11.0, or 0.11.0 itself).

- **The level.** `[ask_first]` is ignored and `groups = false` reads as Off: an Ask first opener becomes Off, never
  Allow.
- **Saves.** The older dashboard's saves keep the table, because `tomlkit` preserves it.
- **The doctor.** In the older release, `dom doctor` warns "Unknown keys in config.toml: ask_first.enabled,
  ask_first.openers_groups" (`_unknown_config_keys`, `dom/doctor.py:423`, `:762-765`). The warning is harmless.
  Deleting the table there is safe too: it only means Off.

**Opener cards that are waiting at rollback.** The older release can still approve them, and it delivers the exact
text shown. It skips the moved-on check, and it counts the send against its shared 10-a-day limit. That is
acceptable, because it needs your tap on exactly those words.

**Rolling forward again.**

- **If you turn groups on in the older release**, `groups = true` wins, and you get Allow, which is what you chose
  there.
- **The edge.** If you turn groups on and then off again in the older release, the file ends with `groups = false`
  and `openers_groups = true`. Read naively, that revives Ask first, although your last choice was Off.
- **The fix: Ask first doesn't survive a release that can't see it** (`lifecycle.reset_ask_first`).
  - At each start, a release that knows Ask first stores its version in the kv table (`ask_first:ran`), in the same
    write as `lifecycle:version`, which every release writes at start and so holds the version that ran last of all.
    One write means a stop during an ordinary upgrade can't leave them apart.
  - At start, before anything reads a level and before `lifecycle:version` moves on: if `ask_first:ran` exists and
    differs from `lifecycle:version`, another release ran in between. If any `[ask_first] openers_*` key is set, Dom
    then removes those keys in one config write, so each opener reads its own switch: Off, or Allow if the owner
    turned the switch on in the older release. It fails closed: the running config reads that even if the write fails.
  - Before the write, `ask_first:ran` becomes `pending:<what is removed>`, which matches no version, and it moves on
    only once the reset is settled. A failed write, or a stop before the start finishes, is tried again at the next
    start, and the notice is still owed.
  - Dom tells the owner each one's level now, even with lifecycle notices off: "Another Dom release ran since this
    one last did, so Ask first was cleared: “Start conversations in groups” is now Off. Set it again in Settings."
  - It also resets after a downgrade that changed nothing, and it misses a hand edit made while Dom was stopped. Both
    are accepted: the reset only ever lands on Off, and the flag stays off until the Settings release.
  - The rejected alternative was a stamp of the `config.toml` revision after each K2 write. Many writers change
    config.toml besides `_save_now` (`save_values` and the provider, studio, onboarding and claim writes), so it would
    reset falsely; and an older release that turns a switch on and off again leaves the file byte-identical, so a
    content stamp can't see that it ran.

**Each level is one `config.toml` write**, through `_save_now` (`model_settings.py:1330`). `_save_setting` (`:1470`)
gains a variant that sets several paths in one document, under the same revision check:

| Level | `openers.groups` | `ask_first.openers_groups` |
|---|---|---|
| Off | `false` | removed |
| Ask first | `false` | `true` |
| Allow | `true` | removed |

One file replace, so a crash can't leave a half-state.

### 7.3 Settings API

**Read.** The existing `GET /api/permissions` (`model_settings.py:1301`) gains fields. All of them are additive.

- **Each `PermissionView`** (`:1100`) gets:
  - `level`;
  - `levels`, the values this control supports, so the UI renders only those (§1.1);
  - for `cross_chat_auto_send`, `levels` is `[ask, allow]`, and the UI labels `allow` as "Undo window", never "Allow"
    (§1.1, §8);
  - `level_revision`, which for a config-backed item is the snapshot revision, so it equals today's `revision`.
- **A new `actions: list[ActionLevelView]`** lists the desktop and Google kinds. Each has:
  - `id: DesktopAction`, `label`, `description`;
  - `area`: `google`, `desktop` or `guests`;
  - `level` and `levels`;
  - `level_revision = digest("policy", action, stored policy or default, updated_at)`. It is per action, so saving
    Calendar never conflicts with Gmail.

**Write.** A new endpoint, `POST /api/permissions/level`. Its body has `extra="forbid"`, `strict=True`:

```json
{"kind": "setting", "id": "openers_groups", "level": "ask", "revision": "<level_revision>"}
{"kind": "action",  "id": "calendar_add",   "level": "allow", "revision": "<level_revision>"}
```

| Case | Result |
|---|---|
| `kind: "setting"` | Goes through `_save_now`. 409 "Configuration changed. Reload settings and try again." on a stale revision. 409 "This one can't be set to Ask first." when the level isn't in `levels`, which includes `ask` while the flag is off. |
| `kind: "action"` | A new store method compares the action's revision and upserts in **one** `BEGIN IMMEDIATE` transaction. 409 on mismatch. `allow` on a `NO_ALLOW_POLICY` kind is refused, as `set_policy` refuses it today (`permissions.py:321`). |
| Any success | Records an owner event ("Set 'Start conversations in groups' to Ask first"). Returns the full `Permissions` view, as every other permission write does. |

**Old writers keep working.**

- `POST /api/permissions` with `enabled` (`:1308`) means Off or Allow. It also removes the `ask_first` key, so an
  old page can never leave a hidden Ask first.
- `POST /api/access/policy` (`api_access.py:253`) stays for the Access page, unrevisioned. It follows the G1
  transition rule for old pages: it can set a policy, but it never approves anything.
- Both apply the §5 cancellation, once PR 1 lands.

### 7.4 Telegram cards

**Opener ask.** It goes through `Proposals.send` like any `cross_chat` card. The heading and lines change when
`body.opener` is set (`summary`, `proposals.py:435`).

- Buttons: `prop:yes:<public id>:<revision>` and `prop:no:…`.
- Public ids are 16 characters (`dom/public_id.py`) and revisions are 16 (`review.py:41`), so the data is
  9 + 16 + 1 + 16 = **42 bytes**, under the 64-byte limit.
- There is no Don't do that: an opener has no `mind_id`.

**Desktop and Google.** Unchanged: `dperm:<once|always|session|invites|reject>:<id>:<20-hex token>`. With
`invites`, the longest name, that is 14 + up to 19 + 1 + 20 = **54 bytes**.

**Test.** A test builds the longest id and revision for each prefix and asserts ≤ 64 bytes (§9).

## 8. Owner-facing copy

**Settings values.** One line under the control:

- **Off:** "Dom doesn't do this."
- **Ask first:** "Dom asks you in your DM each time, and does it only if you approve."
- **Allow:** "Dom does this without asking."

**Exceptions to these lines:**

- **Desktop steps (site visits, logins, downloads, uploads), Ask first:** "In tasks for you, Dom asks you in your DM
  each time. In a task for a group or a friend, nobody can answer, so Ask first works like Off."
- **Messages to other chats.**
  - Ask first: "Every message Dom drafts for another chat waits for your Approve. /relay is off."
  - Undo window: "A message Dom drafts while answering you in your DM goes out after a short undo window, and
    /relay sends your own text at once. A card is still needed when Dom read outside content first, when the leak
    check is unsure, or when Dom starts the draft elsewhere."

**Openers, Ask first detail:** "Dom drafts his first message and sends you a card. It goes out only if you approve
within 2 hours and nobody has written there since. Text only."

**The opener card** (the example is invented):

```
💬 Start a conversation in "Board game night"

did anyone actually finish that campaign? i need to know how it ended

Quiet there for 5 h
Leak check passed · Expires in 2 h
Goes out only if nobody writes there first.

[Approve] [Reject]
```

**The opener after your tap.**

- Approve settles as "✅ Approved". The DM history then says "Sent", or "Not sent: the chat moved on" or "switched
  off".
- Reject says "Rejected".
- Expiry says "Expired".

**What Dom says while waiting.**

- **Openers:** nothing anywhere. The card is the message.
- **Google and bookings:** the tool result already tells the model that nothing has happened yet and not to repeat
  the request. The tool description gets one example of Dom's line: *"sent you a card for it, tap approve and it's
  done"*. Dom doesn't promise the outcome.
- **After an expiry or a Never:** the owner event from §3.1 or §4 is in Dom's context on his next turn, so if you
  ask, he can say *"that card ran out, nothing happened. want me to ask again?"*

**After a restart:** "Dom restarted, so 2 approval cards expired before you answered. Nothing ran. Ask again if you
still want them."

## 9. Test plan and rollout

### 9.1 Tests

**`access.level`**

- The full matrix of switch × `[ask_first]` key × flag gives Off, Ask first or Allow.
- Flag off with the key set gives Off.

**The level API**

- Each transition writes the §7.2 table in one file replace.
- Start with a changed `config.toml` and an `[ask_first]` key set: the key is removed, the opener reads as Off, and
  one owner event is recorded. Start with an unchanged file: the key is kept.
- A stale revision gives 409, and `config.toml` is byte-identical afterwards.
- `ask` while the flag is off gives 409.
- The old `enabled` write clears the key.
- A per-action stale revision gives 409, with a barrier between read and write, and two saves to different actions
  both succeed.
- `allow` on `type_secret` is refused.

**Opener asks**

- Under `ask`, `executor.perform` is never called. One `cross_chat` item is filed, with `body.opener` and the text
  shown on the card.
- Media, stickers and GIFs are dropped, and bubbles are joined with blank lines.
- Filing writes the message key, `SENT_COUNT` and `STARTED` in one `kv_set_many`. A later tick in that chat files
  nothing until someone writes there. Reject and expiry free nothing for the day.
- Delivery after Approve doesn't count the opener again.
- One opener card waits at most, across chats. With 3 of your drafts waiting, no opener card is filed. With an opener
  card waiting, your draft still files: `_card_limit` leaves it out.
- `CrossChatFull`, a private-text `ValueError` and a chat no longer approved each file nothing, send nothing, and
  leave `LAST_ATTEMPT` written.
- Exactly one Jev call per opener, for a group and for a friend's DM.
- Approve with the card's revision delivers exactly that text, once, to that chat.
- A stale revision gives `CHANGED`, and nothing is queued.
- Reject drops it, and nothing is sent.
- A new message in the target after the anchor drops it as "the chat moved on".
- Off while the card waits drops it, and the card is settled.
- Off between approve and delivery: `authorize_message` refuses.
- Ask first → Allow with a card waiting: nothing is sent until the tap.
- A Telegram approval racing a dashboard approval: one wins, and the other sees the settled result.

**Restart**

- `awaiting_approval` survives `reconcile`, and an approval after the restart delivers.
- `sending` at the crash is dropped and never re-sent.
- Expired after the lifetime is dropped.
- No code path approves without a decision. Asserted by scanning the writers of `status = 'approved'` and
  `approval_status = 'approved'`.

**The desktop and Google gaps**

- Never cancels that kind's open cards, the waiter gets `cancelled` and the card says Cancelled.
- A site rule Never cancels only that site.
- Barrier test: Never commits before the claim, so an allowed claim returns None and a reject still settles.
- `_ask_then_perform` with Never set after the claim does not run, and records an owner event.
- At start, one owner event counts the desktop, Google and secret requests that expired, and none is recorded when
  nothing expired.
- Never on `visit_site` leaves a card for a site whose rule says Allow open. A site rule set to Never cancels only that
  site's cards.
- A guest task's step under Ask first is refused with no card.

**Call sites**

- The two scans in §6.3.
- The callback-length test in §7.4.

**Screens** (slice E, not this backend PR)

- Each control renders only its `levels`.
- A conflict asks for a review.
- A denied write leaves the shown value unchanged.

### 9.2 Rollout

1. **PR 1, desktop and Google hardening.**
   - Status: in progress on `t3/never-beats-old-cards`.
   - Contents: the §5 cancellation by effective policy, the atomic Never in the claim, the re-check before
     `perform`, and the restart owner event. The per-action revisioned write goes with whichever PR adds the level
     API.
   - It needs no flag: it only tightens.
2. **PR 2, Ask first for openers.**
   - Contents: `dom/access.py`, `[ask_first]` with `enabled = false`, the level API, and the opener path through
     `cross_chat`.
   - While the flag is off, `levels` for openers is `[off, allow]` and `level()` never returns `ask`. Behaviour is
     unchanged.
3. **A check on Dominic Dev with the flag on**, under `~/dom-dev/devlock.sh`:
   - a group opener ask: approve, reject, and let one expire;
   - "moved on";
   - Off while a card waits;
   - a restart while a card waits;
   - a Docs card cancelled by setting Docs to Never.
4. **Slice E (Settings) renders the levels.** If K2 slips, "Ask first" stays hidden, as the plan says.
5. **Turning the flag on by default** is your call after the Dev check (Q6).

Both PRs follow the release-branch process. Each gets a changelog fragment and an independent review by a Claude
model different from the author.

### 9.3 Do the desktop permission requests fold into this design?

**No. They stay a separate engine.** K2 reuses two of Dom's four ask engines as they are. The other two, secret
requests and T3 send confirmations, are outside Settings: one collects a value, not a decision, and the other is part
of the T3 integration. The two that K2 uses differ in what waits:

- **A desktop or Google ask has a live waiter.** A running desktop step, or a closure holding a Google ticket, waits
  for the answer. Those can't survive a restart, so the right restart behaviour is to expire them.
- **A proposal is a stored, deferred action.** Nothing waits in memory, so it can survive a restart and run later,
  after fresh checks.

Folding one into the other would make a desktop step resumable across restarts, which it isn't, or would make
proposals ephemeral, which loses restart safety. Both engines already use G1 revisions. K2 gives them one Settings
view, the same Off semantics, and the same tests.

## 10. Owner decisions (13 Dec 2026)

The owner approved all six recommendations (with the redesign review's agreeing notes):

1. **Opener card lifetime:** the 2 hours all cross-chat cards use, plus the "moved on" relevance check.
2. **Media in an Ask first opener:** text only in K2.
3. **Profile photo (`studio_profile`):** later, as a small follow-up (the card must show the image and bind to its hash).
4. **Plugin calls:** not now.
5. **Calendar:** one row per kind (add, move, delete) under a Calendar heading.
6. **Default:** off until the release that ships Settings (part 3); on by default there after the owner's Dev check.

The questions as they were asked:

### Open questions (as asked, 12 Dec)

1. **How long does an opener card stay open?** Recommendation: the 2 hours all cross-chat cards use, plus the
   "moved on" check. The moved-on check is what keeps a late approval from landing badly. A separate 30-minute
   lifetime is a second number to remember for little gain.
2. **Can an opener sent under Ask first include a voice note or photo?** Recommendation: text only in K2. A card can
   show text exactly. Media would need a preview and a hash of what was made.
3. **Ask first for the profile photo** (`studio_profile`)? Recommendation: later, as a small follow-up. It
   qualifies, since everyone sees it and it isn't on a reply path, but its card has to show the image, and the
   approval has to bind to the portrait file's hash.
4. **Ask first for plugin calls?** Recommendation: not now. Each plugin version is already approved by hash, and a
   network plugin's arguments are leak-checked. A card in the middle of a reply would mean answering later.
   Revisit if you want a per-plugin "ask before each call" for network plugins in your DM only.
5. **Calendar as one control, or three?** Recommendation: one row per kind (add, move, delete), grouped under a
   Calendar heading. One control writing three policies is a partial-write risk, and the kinds already differ:
   create is always asked.
6. **Turn the flag on by default after the Dev check?** Recommendation: yes, in the release that ships Settings
   (part 3). Until then it stays off, and nothing changes for you.
