# Stage 5: safety

Date: 2026-12-08. Status: proposal for the owner; docs only, no product code. Checked against `main` at df9ce715
(`dom/secrets.py`, `dom/secret_patterns.py`, `dom/desktop/permissions.py`, `dom/desktop/worker.py`,
`dom/google_tools.py`, `dom/plugins/`, `dom/guard.py`, `dom/cross_chat.py`, `dom/tools.py`, migrations up to 0057).
It builds on [credentials and permissions](2026-11-27-credentials-and-permissions.md) and sits beside
[the cross-chat rules](2026-12-07-cross-chat-initiative.md) and [plugins as builds](2026-12-07-plugins-as-builds.md).

The three seeds the owner approved from the Muse study: **permissions per capability**, **send allowances with a
scope**, and **credentials the model only ever holds by name**. Most of each already exists in Dom. This spec
lists what is really missing and proposes seven small PRs. Two can ship with v0.10.

## Owner summary (one page)

**What changes for you.**

| # | Change | Example |
|---|---|---|
| 1 | A calendar change that emails other people always asks first. | You once tapped Allow always on "Add a calendar event". Today that also covers an event with guests, and Google emails them. After this, an event with guests shows its card every time. |
| 2 | A key or token pasted into a chat is never read, kept or remembered. | You paste an API key into your DM. Dom's reply says he did not read it and offers the secure entry card. The key is not in his history, his notes, his search index or any model request. |
| 3 | You can allow one recipient, not a whole kind of action. | The guest card gains "Always allow invites to this address". Access lists every lasting allowance, each with Remove. |
| 4 | A saved secret can be used, by name. | You save "bus API key" on the secure card. A plugin you approved, which declares that it uses it, gets it when it runs. Dom himself never sees the value. |
| 5 | A plugin with internet access can no longer reach your home network. | On the Pi, network plugins move to the same no-LAN network the desktop uses. |

**What does not change.** Approval cards, site rules, saved logins, the leak check, the sandboxes and ZDR routing
all stay as they are. Nothing here loosens a rule. Changes 1, 2 and 5 only tighten; 3 and 4 add a narrower way to
say yes.

**What can ship by tomorrow night.** Changes 1 and 2. The rest wait for the open plugin, cross-chat and dashboard
PRs to merge (§7).

## 1. Goals and non-goals

**Goals.**
- No raw secret reaches a model, a note, a search index or a trace because someone typed it into a chat.
- A secret the owner saved can do work without any model seeing it.
- A lasting "yes" covers exactly what the card showed: one recipient, one plugin, one site.
- Every lasting allowance is listed in one place and can be removed there.
- Each change is a small PR that tightens or narrows. None adds a new way for Dom to act unasked.

**Non-goals.**
- A password manager. The store keeps what Dom needs, with no sharing, sync or autofill outside the desktop.
- Protecting against someone who holds both `.env` and `state.db`. That stays as documented in `docs/concepts/security.md`.
- New connectors. This is about the ones Dom has: Telegram, Google, the desktop, plugins, T3 Code.
- Replacing the cross-chat rules. Sends between Telegram chats keep `mind_rules` (PR #260).

## 2. What Dom already does

The survey, by seed. "Enough" means this spec proposes no change there.

| Area | Today | Verdict |
|---|---|---|
| **Desktop browser** | Four site-scoped kinds: visit, fill a saved login, download, upload. Each is Ask, Allow or Never, with rules per site and Allow once or Allow always on the card (`dom/desktop/permissions.py:43`, `:63-67`). | Enough. This matches the Muse study's browser permissions one for one. |
| **Google writes** | Eleven kinds, each Ask, Allow or Never: calendar create, add, move, delete; Gmail draft; Doc create and append; Sheet create, append and update; booking (`permissions.py:45-49`, `:69-79`). Scopes are the narrowest Google offers (`calendar.app.created`, `drive.file`, `contacts.readonly`). Dom cannot send mail. | One gap: guests (§3, gap 1). |
| **Google reads** | A switch per service, checked again in each handler; owner DM only. | Enough. |
| **Sends between Telegram chats** | A card by default. A 30 s preview with Cancel only while answering the owner, with the private-text check and the leak score (`dom/config.py:1275`). A reply that read outside content gets a card unless the owner named the chat and Jev agrees. Rules per chat, person or pair arrive with PR #260. | Enough once #260 merges. |
| **Scheduled jobs** | The owner approves the wording, schedule and queries. Output goes only to the owner DM, screened by Jev. | Enough. A job has nothing to send elsewhere. |
| **Saved logins** | The model holds a login id and a masked name. The password is typed over VNC, never through a model, a tool result, a log or a trace, and only on the matching HTTPS site after the owner's Allow. | Enough. This is already an opaque handle. |
| **Secret entry** | `request_secret` sends a one-time link to a dashboard form. Dom learns only that the secret is set (`dom/tools.py:1270`). | Two gaps: nothing can use a stored secret, and a pasted one is not stopped (§3, gaps 2 and 3). |
| **Redaction** | Instance keys and a desktop task's login are replaced in tool results, turn logs, usage rows and traces. The tracer also redacts key shapes. | Enough for what leaves a tool. It does not cover what arrives in a chat (gap 2). |
| **Outside content** | Fenced as untrusted. A reply that read it loses its free sends, free guest invites, free Drive writes and free desktop starts. | Enough. |
| **Plugins** | Bubblewrap, seccomp, a cleared environment, approval of the exact hash, leak check on network plugin arguments. | Two gaps: no way to hold a key, and the LAN (gaps 3 and 4). |
| **Desktop sandbox** | LAN probes before start, no internet during builds, guest and self-directed tasks read-only with no logins. | One residual: gap 5. |
| **Coding agents** | A subscription agent's process gets six harmless environment variables and none of Dom's keys (`dom/acp.py:56`, `:160`). | Enough. |
| **Providers** | ZDR routing by default; a warning when the owner picks a provider without it. | Enough. |

## 3. The gaps, with evidence

**Gap 1. Allow always on a calendar kind also covers emailing guests.** Adding, moving or deleting an event with
guests makes Google email them. The card is forced only when the reply read outside content:
`always_ask=outside and bool(attendees)` (`dom/google_tools.py:611`, and the same at `:661` and `:688`). The
calendar kinds are global, so Allow always flips the policy for the whole kind (`permissions.py:56`, `:694`).
One tap on a card for a private event therefore allows invites to any address later. This is the only Google
write that reaches other people without a card.

**Gap 2. A secret pasted into a chat goes everywhere.** A message is stored as it arrives
(`dom/telegram/handlers.py:367`). Nothing looks for a credential first. The text then reaches the chat model, the
message search index, the memory pass and so possibly the notes. Dom already knows the shapes: `dom/secret_patterns.py:5-21`
has API keys, HTTP auth tokens (bearer-style and basic-auth), bot tokens and credential header fields. They are used only by the tracer,
the doctor and settings validation (`dom/tracer.py:38`, `dom/doctor.py:39`). The secure card tells the owner
"Never paste secrets in chat", and nothing enforces it.

**Gap 3. A stored secret is a dead end.** `request_secret` with the default target writes to the `owner_secret`
namespace (`dom/secrets.py:770`). Nothing reads it back: the only reads of the store are Google's tokens
(`dom/google.py:321`, `:570`) and saved logins (`permissions.py:394`, `:438`). So Dom can ask for a secret and
then has no safe way to use it. A network plugin that needs an API key has two choices today, both bad: the key
written into its code, where the building model, the project's git history and the approval card all see it, or
the key passed as a tool argument by the chat model. The plugin manifest has no field for a secret, and the
sandbox clears the environment (`dom/plugins/runner.py:345`).

**Gap 4. A network plugin on the Pi can reach the home network.** With `network = true` the Bubblewrap sandbox
shares the host's network (`runner.py:344`), and the card says so: "can reach the internet and your local network"
(`dom/plugins/manifest.py:24`). Arguments are checked for secrets and private notes, not for where they point. A
plugin that fetches an address it was given can be pointed at a router page or another LAN service by a
prompt-injected turn. The container runner in PR #245 already has a network with internet and no LAN, but only
hosts without Bubblewrap use it.

**Gap 5 (residual, no PR proposed yet). An owner desktop task can act on a signed-in site.** In an owner task
`click`, `fill` and `press` are unrestricted (`dom/desktop/tools.py:34-38`); posting, sending and buying are held
back by the prompt alone (`dom/desktop/worker.py:55-58`). The read-only rules exist in code, but only for
self-directed and guest tasks (`worker.py:1942-1965`). See §6.

**Not gaps.** Read permissions for Google, Telegram send allowances, job sends, saved logins and the agents'
environment were each checked and need nothing (§2).

## 4. The design

### 4.1 Guests always ask (gap 1)

In `_add_event`, `_move_event` and `_delete_event`, `always_ask` becomes `bool(attendees)`. A change that emails
someone shows its card whatever the policy and whatever the reply read. The card already lists the guests. The
policy's description on the dashboard gains one sentence: "An event with guests always asks."

This is the whole of PR S1. It is deliberately blunt: it closes the gap tomorrow, and §4.3 then gives the owner a
narrower way to say yes.

### 4.2 A pasted secret never lands (gap 2)

A new small module, `dom/secret_guard.py`, with one pure function: `mask(text, instance_secrets) -> (text, count)`.
It replaces each match of the shapes in `secret_patterns.py`, and each of the instance's own secret values, with
`[secret removed]`. It runs where a Telegram message becomes Dom's own message object, before the first store
write, for new messages, edits and captions, in every chat.

- **What is kept.** The masked text only. The value is dropped at once: it is never stored, logged, indexed,
  traced or sent to a model, and it is not held for later.
- **What the owner sees, in the owner DM.** A notice: "That looked like a key or token, so I didn't read or keep
  it." with one button, **Save it securely**, which opens the existing secure entry card. The turn's note tells
  Dom the same, so he neither asks for it again nor pretends to have it.
- **The Telegram message.** In the owner DM Dom deletes the pasted message if Telegram lets a bot do that
  (to be verified on Dev). If it does not, the notice says "delete that message".
- **Other chats.** The same masking, with no notice and no deletion. A friend's token should not sit in Dom's
  memory either.
- **What it cannot catch.** Only shapes: provider keys, HTTP auth tokens, bot tokens, credential headers,
  and Dom's own keys. A plain password in a sentence looks like any other word and is not caught. The rule for
  the model stays: never ask for a password, use `request_secret`.
- **False positives.** A long identifier that matches a key shape is masked too. These are the same patterns the
  tracer already applies to every trace. In the owner DM the notice says what happened, so nothing is lost
  silently there; S2's tests include ordinary long words, links and ids that must pass untouched.

### 4.3 Allowances: one table, one list (seed 2)

A lasting "yes" narrower than a whole kind is an **allowance**: `(kind, subject, target)`, with when and how it
was made.

| Kind | Subject | Target | Made by |
|---|---|---|---|
| `calendar_invite` | none | one email address | "Always allow invites to this address" on a guest card |
| `plugin_secret` | a secret's name | one plugin | approving a plugin version that declares the secret |
| `site_secret` | a secret's name | one site | Allow always on a "type this secret" card (§4.5) |

Rules:
- Only the owner makes one, from a card or the dashboard. No tool can add, widen or remove one.
- A reply that read outside content cannot use one: it gets the card, as today.
- Access gains an **Allowances** list: what, for whom, since when, with **Remove**. Removing takes effect on the
  next check.
- Removing a secret removes its allowances. Disconnecting Google removes the invite allowances.
- It is one table and one module (`dom/allowances.py`, free functions over a connection, the pattern
  `dom/active_context/db.py` uses), so `dom/store/store.py` gains nothing but the migration entry.

With the table in place, PR S4 relaxes §4.1 exactly as far as the owner chose: an event whose guests are all
allowed, in a reply that read nothing from outside, follows the kind's policy again.

Per-site rules for the desktop and `mind_rules` for chats stay where they are. They already are scoped
allowances, with their own lists. Merging the three tables would be churn for no gain.

### 4.4 Secrets by name, for plugins (gap 3)

A secret's name is its handle: the slug the secure card already stores (`owner_secrets.key`). Dom may know and
say the name. He never holds the value.

- **Manifest.** `plugin.toml` gains `secrets = ["bus-api-key"]`, at most 4. It is a surface change, so adding
  one needs a new approval.
- **The card.** "Uses your saved secret: bus-api-key" as its own line. Approving the version writes the
  `plugin_secret` allowance. A secret that is not saved yet shows "not set", with a button to the secure card.
- **At call time.** Dom's code reads each allowed secret and adds it to the request line the plugin already
  receives. `_dom.secret("bus-api-key")` returns it inside the sandbox. It is never a tool argument and never in
  the tool list.
- **On the way back.** The values are registered for redaction for that call, so a result that echoes the key
  reaches the model as `[redacted]`. Storage writes are redacted the same way, so a key cannot be parked in the
  plugin's storage.
- **Trials and checks.** A trial, a build check and a page check get a fixed fake value, never the real one.
- **Who may declare one.** Only owner-only plugins, the rule storage and network already follow (`manifest.py:144`).

The approved plugin code does see the value while it runs. That is the trust the owner gives by approving that
exact hash, and it is the same trust the desktop browser gets when a login is typed into it. Decision 4 offers
the stricter design.

### 4.5 Secrets by name, on the desktop (gap 3)

A worker tool, `type_secret(name, selector?)`, for the cases a saved login does not cover: an API key into a
settings page, a backup code. It reuses the saved-login path whole: HTTPS origin check from the tabs API, focus
checks before and after, keystrokes over VNC only, the per-run redaction set, and no submit. It needs a
`site_secret` allowance or an Allow on a card that names the secret and the site. Owner tasks only.

This is the lowest-value piece: saved logins cover most sign-ins. It is designed here so the handle model is
complete, and built last (§7, decision 5).

### 4.6 Network plugins off the LAN (gap 4)

Once PR #245 has merged, a network plugin uses the container runner wherever Docker and the desktop network
exist, the Pi included. Offline plugins keep Bubblewrap. The card's notice then reads "can reach the internet",
and where no such network exists the plugin stays unavailable with the reason shown, not silently back on the
host network.

Cost: one container start per network plugin call. It is to be measured on Dev before the PR merges. Offline
plugins are unaffected.

## 5. Build plan

Small PRs. Each has unit tests with the fake clock and bot, and a check on Dominic Dev before it merges. Live
tests run only on Dev, never the real Dom. No PR here needs a changelog entry beyond its own fragment.

| PR | What | Tests | Dev check | Collides with |
|---|---|---|---|---|
| **S1. Guests always ask** | §4.1. `dom/google_tools.py`, the policy text in `permissions.py`, `docs/guides/google.md`, `docs/concepts/privacy.md`. | With the kind on Allow: an event with a guest asks; one without does not; move and delete the same; a tainted reply unchanged. | Set "Add a calendar event" to Allow. Add an event alone: no card. Add one with a guest: a card. | Nothing. |
| **S2. Pasted secrets** | §4.2. `dom/secret_guard.py`, one call in the Telegram ingest path, the notice and its button, the turn note. | Each shape and each instance key is masked in the stored row, the search index and the model request (a canary test like the saved-login one). Edits and captions. No notice outside the owner DM. An ordinary long word is left alone. Deletion failing still masks. | Paste a made-up key in the Dev DM: the notice arrives, the message is gone or flagged, "what did I just send?" shows no key. Search for it on the dashboard: nothing. | `dom/telegram/handlers.py` (6 open PRs). The hook is a few lines; rebase it last, or land it right after cross-chat 1a to 1e. |
| **S3. Allowances** | §4.3. Migration (the next free number at build time; 0058 to 0061 are taken), `dom/allowances.py`, `GET` and remove routes in `dom/web/api_access.py`, the Access list. | Add, list and remove. A removed allowance fails the next check. Deleting a secret removes its rows. Same-origin and owner auth on the routes. Migration from 61. | Seed one row on Dev, see it on Access, remove it. | Migration numbering (#248, #256, #260, #264). The dashboard bundle (every open web PR). Wait for both. |
| **S4. Invites per recipient** | The guest card's "Always allow invites to this address"; §4.1 relaxed for allowed guests. | All guests allowed and an untainted reply follows the policy; one unknown guest asks; a tainted reply asks; an address is matched exactly, lower-cased. | Allow one address from a card. Invite it again: no card. Invite a second address: a card. Remove the allowance: a card again. | After S3. `permissions.py` and `google_tools.py` are free. |
| **S5. Plugin secrets** | §4.4. `dom/plugins/manifest.py`, `registry.py`, `runner.py` and the container runner, `tools.py`, `dom_plugin.py`; the card line. | The value never appears in a model request, tool argument, tool result, trace, turn log, usage row or plugin storage (canary). A trial gets the fake. An undeclared name returns nothing. Removing the allowance stops it at the next call. Adding a secret is a surface change. | On Dev, build a small plugin that calls a public echo service with a saved made-up key. Ask Dom what the key is: he cannot say. | The whole plugin stack (#245, #252, #257, #258, #259, #264, #265). After S3. |
| **S6. Network plugins off the LAN** | §4.6. Runner selection in `dom/plugins/`, the notice text, `dom doctor`. | A network plugin picks the container runner when it is available; an offline one keeps Bubblewrap; no fallback to the host network. | On Dev the probe plugin reaches a public site and fails to reach the LAN probe addresses the desktop already uses. Time ten calls. | After #245. Same files as S5. |
| **S7. Type a secret on the desktop** | §4.5. `dom/desktop/worker.py`, `tools.py`, `permissions.py`. | The saved-login tests, repeated for a secret: wrong origin, lost focus, no HTTP path, redaction, guest and self-directed tasks never offered it. | Type a made-up key into a test page's field on Dev; the report shows `[redacted]`. | `dom/desktop/worker.py` (3 open PRs). After S3. |

## 6. Considered and not proposed

| Idea | Why not |
|---|---|
| Ask, Allow or Deny for each Google read | The service switches, the narrow scopes and the owner-DM-only rule already do this. A card per read would train the owner to tap through cards. |
| Allowances per recipient for Telegram sends | `mind_rules` (PR #260) is exactly this, with its own list. A second mechanism would only confuse. |
| Hiding one-time codes in mail behind handles | The owner asks Dom for them ("what's the code they just sent?"). They expire in minutes and stay in the owner DM's route. The cost is a new protected read path for little gain. |
| A broker so plugin code never sees a secret, with declared hosts | The right long-term shape, and not small: the one-line plugin protocol becomes a conversation, and every plugin's HTTP goes through Dom. Worth a design once plugins are in real use (decision 4). |
| A protocol firewall for the sandbox (SSH, mail, databases, raw sockets) | The desktop already fails to start if it can reach the LAN, and builds have no internet. S6 covers plugins. Toggles per protocol would guard doors nothing uses. |
| An "ask about everything" switch | Cheap, but it is a mode the owner must remember to leave. Each policy can already be set to Ask, and `cross_chat_auto_send` can be turned off. Revisit if the owner wants one tap for travel. |
| A code gate before posting or buying on a signed-in site (gap 5) | Real, but not small and easy to get wrong: a click is a click, and "is this a purchase?" is a guess. The honest version is a per-site "may act here" permission that makes signed-in sites read-only until allowed, reusing the read-only rules of self-directed tasks. It needs its own short spec and Dev time on real sites. Proposed for after v0.10 (decision 6). |
| Lasting allowance for a purchase | Never. A payment hands off to the owner today, and stays that way. |
| Merging desktop site rules, chat rules and allowances into one table | Three small tables that each fit their job. A merge is a migration of live permissions for no change in behaviour. |

## 7. Risks

| Risk | Mitigation |
|---|---|
| S1 annoys: every event with a guest asks | It is one card for an action that emails someone. S4 follows with per-recipient allow. If S4 slips, the owner still has the card's Allow once. |
| S2 masks something that was not a secret | Shapes only, the ones traces already use. The notice says what happened. The owner can send the text again in other words. |
| S2 gives false comfort | The docs and the notice say plainly that a password in a sentence is not caught. |
| The pasted key was already read by Telegram and the owner's devices | True, and outside Dom. The notice says to rotate a key that matters. |
| S5: an approved plugin misuses a secret | Approval is per exact hash; the card names the secret; an update needs approval again; S6 keeps it off the LAN; the allowance can be removed in one tap. |
| S5: a result echoes the secret in another encoding | Redaction covers the plain value, as it does for logins today. The tracer's wider forms (JSON-escaped, URL, base64) are reused for the tool result. |
| S6 slows network plugins on the Pi | Measured on Dev first. If it is too slow, decision 3 falls back to keeping Bubblewrap with the notice as it is. |
| Allowances pile up unseen | One list, with dates. A later `dom doctor` check can flag one that is old and unused; not in this stage. |
| Merge collisions | S1 touches only free files. Everything else is ordered behind the open stacks in §5. |

## 8. What ships when

- **By tomorrow night (9 Dec), with v0.10:** S1 and S2. S1 is about ten lines and its tests. S2 is one new module,
  one hook and a notice; it needs the one Dev answer about deleting a message, and it lands after the cross-chat
  PRs that touch the handlers, or is rebased over them.
- **Right after the open stacks merge (v0.10.1):** S3 and S4, then S6.
- **With the next plugin work:** S5.
- **When a task needs it:** S7.

S3 could be forced into v0.10 by building it against a guessed migration number, but it would then be rebased
over four migrations and every dashboard PR. It is not worth the risk for one day.

## 9. Owner decisions

1. **Should a calendar change with guests always ask, starting now?** Recommended: yes (S1). It is the one Google
   action that reaches other people, and today one Allow always tap covers it for every address.
2. **When a key is pasted, drop it, or hold it for a "Keep" tap?** Recommended: drop it and offer the secure
   card. Holding it means the value sits in memory waiting, and naming it needs the form anyway. Mask in every
   chat; show the notice and delete the message only in your DM.
3. **Move network plugins on the Pi to the no-LAN container network (S6)?** Recommended: yes, if ten calls on Dev
   average under two seconds of added start time. The alternative keeps today's notice that such a plugin can
   reach your home network.
4. **Plugin secrets: hand the value to the approved plugin code, or build a broker so the code never sees it?**
   Recommended: hand it to the approved code now (S5). The broker is the stricter design and several times the
   work; decide again once two or three network plugins exist.
5. **Build "type a secret on the desktop" (S7)?** Recommended: design accepted, build only when a real task needs
   it. Saved logins cover sign-ins today.
6. **Make signed-in sites read-only for the desktop until you allow acting there (gap 5)?** Recommended: yes, as
   its own short spec after v0.10. It is the largest remaining gap, and the wrong day to rush it.
