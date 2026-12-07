# Dom makes plugins: plugins as builds, and pitches from real gaps

Status: draft for the owner, 2026-12-07. Docs only, nothing built yet. Section 7 (plugin pages) was added the same day.

> Owner decision, 7 Dec: do both, A first. **A.** "Make me a plugin that…" goes through the build pipeline and ends
> as the plugin card the owner approves. **B.** In nightly reflection Dom notices a capability gap that keeps coming
> up and pitches a plugin in one short message. He never builds it unasked. Jev decides whether a gap is worth a
> pitch, never regex. Pitches are rate-limited, and the owner can say "not that".

The real Dom has never made a plugin. Today `draft_plugin` asks one drafting model for one JSON reply
(`proposals._write_draft` with `PLUGIN_DRAFT_FORMAT`). The registry stages it, runs one offline trial in Bubblewrap
and files a card. Nobody has run any tests on it. Builds (#231, #232, #236, shipping in v0.9.19) already give Dom a
git project, an engine, a build with no internet, checks in throwaway containers and a receipt written by Dom's code.
This spec joins the two and changes neither safety model.

## 1. What stays the same

- **Approval.** A plugin goes live only after the owner opens `/app/system/plugins/<name>/<hash>` (`mark_reviewed`)
  and approves that exact hash (`PluginRegistry._decide`). The card's review link comes first, as it does today.
- **The plugin format.** `plugin.toml` and `main.py`, at most 10 files and 64 KB (`dom/plugins/manifest.py`). The
  `_dom` helper, scopes, storage, and the owner-DM-only rule for network plugins stay as they are.
- **The runner.** Plugins run in Bubblewrap with seccomp (`dom/plugins/runner.py`). Arguments sent to a network
  plugin go through the leak check (`plugins/tools.py`).
- **Builds.** The build container has no internet and is removed after each build. The checks run on the commit
  alone. The receipt reports only what Dom's code checked (`dom/projects.py`, `dom/desktop/build.py`).

**Where unreviewed code may run.** Plugin code may run before approval in three places only. The first is the
build container, cut off from the internet. The second is the throwaway check containers, which have no network.
The third is the plugin sandbox trial, which runs offline with disposable empty storage. Unreviewed code never runs
as a tool, command, panel or page. It never runs with network access or with the plugin's real storage. That holds until
the owner has reviewed and approved its hash. The one network run before approval, the live check in §4, needs the
owner to have reviewed that hash first.

## 2. A. A plugin project

A plugin project is an owner project with one more manifest key. It is not a new project kind, so staging,
`check_spec`, size caps, Files → Projects and the "one build at a time" rule apply unchanged.

```
projects/owner/plugin-bus-times/      project name: "plugin-" + the plugin name with _ → -
  dom-project.toml                    Dom's: name, why, plugin = "bus_times"; the test command is fixed; no run or port
  plugin/plugin.toml                  the plugin's own manifest (manifest.py rules); its name must equal `plugin`
  plugin/main.py                      plus up to 8 more .py files: exactly the bytes that ship
  tests/test_*.py                     stdlib unittest; never shipped
  fixtures/                           saved sample responses for a network plugin (§4); never shipped
```

- **Two manifests, two owners.** Dom's code writes `dom-project.toml`, and a build never changes it (§5). The engine
  writes `plugin/plugin.toml`, and the card shows what it declares. `Manifest.parse` already reports any change to
  tools, commands, panels, network or storage as a surface change.
- **Fixed commands.** For a project with a `plugin` key, Dom sets the test command to
  `python3 -m unittest discover -s tests`, with no run command and no port. The owner never has to state them.
  The check container gets Dom's own `_dom` (`dom_plugin.py`) and a small `domtest.call(kind, name, args)` read-only
  on its path. `domtest.call` runs `plugin/main.py` with one request line on stdin, the same way the runner does, so
  tests use the real protocol and never import `main.py`. `validate_plugin` already refuses a project that ships its
  own `_dom`.
- **A new set of required checks:** `build_plugin` = `built`, `tests`, `plugin`. `missing_checks` refuses the build
  when there is no `tests/` folder.
- **The brief.** The engine gets `BUILD_NOTE`, the existing `PLUGIN_DRAFT_FORMAT` and this layout. Built plugins
  must have a `self_test`, which is optional for hand-made ones.
- **The engine.** Engine A (Dom's hands) is the default. Engine B, the subscription agent, runs only when the owner
  taps for it, as decided on 6 Dec.

**The `plugin` receipt check.** It runs after `tests`, in `build.verify`, on the commit's bytes:

1. Read `plugin/` from the archive the checks already use, then run `validate_plugin(name, files)` on the host. This
   step only parses. The receipt records `plugin_hash` and the declared surfaces, including `network` and `storage`.
2. Run the plugin sandbox trial, `trial.test_run`, with the same request it sends today. On a host with Bubblewrap
   it runs in the real runner. Without Bubblewrap, as on macOS Dev, it runs in a throwaway check container with no
   network, through a small runner with the same `trial()` method. The receipt names which one ran. On a Bubblewrap
   host the result is stored as that hash's test run (`store.set_plugin_test_run`), so the card shows it and it
   never runs twice.

`projects.outcome` stays the only place that decides. A build is `done` only when all three checks pass and none of
the existing rigging signs are present: test files changed between builds, changed git settings, or the cut not
holding. `receipt_lines` gains one line, for example `Plugin: valid, trial passed (self-test, 40 ms), hash 3fa2…`.

## 3. From receipt to the plugin card

- **Only a `done` plugin build makes a card.** A `partial` or `blocked` build ends as builds do today: Dom reports
  from the receipt, and the owner can ask again.
- When a plugin build is `done`, Dom's code takes the exact `plugin/` bytes from the commit and calls
  `proposals.create("plugin", …, source="build")`. That goes through `_draft_plugin` without the drafting model
  (`authored=True`), and on to `registry.draft(plugin)`. That stages those bytes at `plugins/<name>/` as `pending`.
  The card's hash is `plugin_hash` from the receipt. If the bytes on disk change before approval, the card already
  says "Plugin changed".
- **One card.** The existing card, Waiting for you, and the review page. The proposal body gains `build`: the task
  ref and the receipt lines. The review page adds a "Built in #d12 · tests pass · trial passed" line, with a link to
  the commit under Files → Projects. Test files are not shipped, so they are not reviewed as plugin code. The review
  page shows them below, collapsed and marked "not shipped".
- **The entry point.** `draft_plugin(name, brief)` keeps its name and its owner-DM-only scope, and gains optional
  `sample_urls` (§4). It no longer drafts in one reply. It starts a build with `build_plugin` checks and
  `create = {why, plugin}`. If the turn is tainted, it holds on the same start card a build uses
  (`_hold_desktop_task`). If builds are off, it says so and does nothing (decision 1). Guests and groups never start
  one, as for any build.
- **The turn ledger.** Dom may say "made it" only after a receipt says `done`. He may say "it's live" only after the
  owner approves.

## 4. Network plugins

Plugins with `network = true` are owner-DM only, and builds have no internet. They get three steps, and all three
use existing rules:

1. **Samples before the cut.** The build spec may name up to 3 public HTTPS `sample_urls`, which the start card
   shows. Before the internet is cut, Dom's code fetches each URL once with a GET through the desktop's browser,
   which already blocks the LAN. It never uses the engine or the host for this. Each response is capped at 256 KB of
   text and saved to `fixtures/` under a header that marks it as web text. That is all the internet such a build
   sees. A failed fetch is left out and noted on the receipt.
2. **Offline tests and an offline trial.** The tests replace `urllib.request.urlopen` with the saved samples using
   `unittest.mock`. The self-test must pass offline, so it must not need the network. The receipt says
   `Network: not tried; offline tests only`.
3. **A live check after review.** On the review page of a reviewed network plugin, a **Try it live** button runs that
   hash's `self_test` once with network on (`runner.trial(…, network=True)`, at most 3 times per hash). This is the
   owner's own run, with the same leak check, and the self-test takes no arguments. The result goes on the card. Under
   decision 2, Approve waits for a passing live check. A failing one offers **Ask Dom to fix**, which starts an
   update build (§5) whose brief carries the failure text as data.

## 5. Updates and the manifest lock

- **An update is another build** on the same project: "make bus_times also show the last bus". It is a new commit,
  so it gets a new hash, a new receipt and a new card. The review page shows the diff against the approved snapshot
  (`plugin-files:<name>`), and `surfaces_changed` covers a switch to network. Dom never updates an approved plugin
  without being asked.
- **While an update waits**, the approved version is off. That is today's registry behaviour: `_approved` needs the
  bytes on disk to match `approved_hash`. The card says so. **Reject** brings the approved version back: the
  registry rewrites the approved snapshot to `plugins/<name>/`, checks that its hash equals `approved_hash`, and sets
  the row back to approved. Today a rejected update leaves the owner with no working plugin. A separate pending folder
  would keep the old version live, but it needs two versions per store row. It can wait until the gap is felt.
- **Hand edits** to `plugins/<name>/` still show up on a scan as pending, as today. The project is where builds
  start from. If the folder and the project's head differ, the next build's start card says so.

**Stop Dom from editing `dom-project.toml` during a build (all builds, not only plugins).** In the Dev test, Dom added
`--bind 127.0.0.1` to his own run command. `BUILD_NOTE` says the app "must bind 127.0.0.1 on $PORT", and he took that
as an instruction to change the command. The receipt showed `manifest_changed`, and the next build was refused.

- In a build, `edit_file` and `write_file` refuse `dom-project.toml` at the project root, with this message:
  "dom-project.toml belongs to Dom and the owner; the checks use the copy this build started with. Change the app
  instead (it gets $PORT and must listen on 127.0.0.1). If the command itself is wrong, say so in your finish."
- `BUILD_NOTE` is reworded: the app must listen on 127.0.0.1 at `$PORT`, and the commands are fixed for this build.
- At `close`, the helper restores `dom-project.toml` from the base commit before it commits, so an edit made through
  `run_shell` is dropped too. The receipt says `manifest_restored` as information, and the next build is not
  blocked. The host check stays authoritative: if the commit still changes the file, the current `manifest_changed`
  rule applies.
- If the engine suggests a different command in its finish, Dom passes it on as a suggestion. The owner restates the
  commands through the path that already exists.

## 6. B. Dom notices the need

**Where it lives: noticings, not `mind`.** The nightly noticings pass (`dom/noticings.py`) is already owner-only. It
has one small model call a night, a card with "Let's do it" and "Not now", at most one opener a day, and a dismissed
history that feeds the next night. The `mind` table planned in PR #240 holds items about people across chats. Those
items expire within hours to days and feed chat turns, and a pitch is none of those. So a pitch is a noticing of a
new kind, `plugin`. No new store is needed.

**Evidence, gathered by code first:**
- Owner-DM turns from the last 14 days whose trace has a `<tool> refused` step. The input is the tool name and a
  count, never the arguments.
- Owner-DM replies where Dom said he couldn't do something. These come from the noticings call's existing reading of
  owner-DM messages, which now also has an optional `plugin_gap` output: at most one gap, as one line plus the ids of
  the messages it rests on.
- No group or friend-DM content is used (decision 3).

**The decision is Jev's.** One Jev question per night, and only when a gap was proposed: "Is this a capability gap
the owner hit on at least two different days, that a small plugin without logins or private data could close, and
that is not like a pitch he declined?" The choices are `pitch`, `not_repeated`, `not_pluggable`, `declined_before`
and `already_have`, taken only at 0.8 or more. The input lists his declined plugin pitches and the approved plugins,
so Jev can match them. If Jev is down, there is no pitch: the decision fails closed. Code then checks that the
evidence is real owner-DM rows on two or more local days.

**The pitch.** One short message on the noticing card, in Dom's voice, for example: "You've asked me for bus times
twice this week and I couldn't. Want me to build a small plugin for it? It would need the internet." The card has
three buttons:
- **Build it** starts the plugin build (§3) with Dom's brief. The tap is the start approval. The plugin card
  afterwards is the second gate.
- **Not now** works as it does today: the pitch is dismissed and may come back after 30 days if the gap keeps
  happening.
- **Not that** marks the pitch `declined`. It is kept for 180 days and passed to Jev as `declined_before`.

**Pacing and control.** At most 1 plugin pitch a week and 1 open at a time. A pitch counts within the noticings cap
of one opener a day. There is no pitch while the owner is away or while builds are off. A Settings switch, `Pitch
plugins`, defaults to on. Saying "stop pitching plugins" in words turns it off, and Jev's owner-intent check
(`dom/intent.py`) makes sure the switch was actually saved before Dom says "got it".

**Build nights (coding design §8 step 3, and that design's owner decision 6).** Build nights are Dom's own projects in
`projects/own/`, chosen from his interests, each approved through the Ask flow and run in the one-task-a-night slot.
A plugin pitch is the owner-facing version: it comes from the owner's needs, its project goes in `projects/owner/`,
and once tapped it runs as an owner build, outside the night slot. A build night never makes a plugin. The only way
code becomes one of Dom's tools is a plugin build and the owner's review. When build nights ship, a night carries at
most one ask to the owner: a build-night ask or a plugin pitch.

## 7. C. Plugin pages, shared with friends (after A and B)

> Owner, 7 Dec: plugins get their own UI, and it can be shared with friends in chats. Not with other Dom owners:
> no catalog, no export.

Today a plugin's only surfaces are slash commands, which reply in plain text, and dashboard panels, which return
data that Dom renders with his own template (`dom/plugins/surfaces.py`, `PluginPanel.svelte`). No plugin code runs
in a browser. A page changes that, so it gets its own origin, its own listener and its own sign-in.

**The page in the manifest.** A plugin may declare a page in `plugin.toml`:
`[page] entry = "page/index.html"`, `title`, and `scopes` (`owner_dm`, `friend_dm`, `group`).
- **Files.** Up to 5 files under `page/`, using `.html`, `.css`, `.js` or `.svg`, at most 256 KB in all. They count
  toward a raised plugin cap of 320 KB. The text checks that `.py` files get apply here too.
- **One hash.** The page files are part of the plugin's hash. So the page is reviewed with the code, shown as a diff
  on updates, and approved per version, and a stale page can't outlive its approval. `_surfaces` gains `page`, so a
  change to the page's scopes shows as a surface change.
- **Scope rule.** A page may use only the plugin's own tools whose scopes include the viewer's scope. It adds no new
  backend. A network or storage plugin's page stays owner-only, because the manifest rule already holds those
  plugins to `owner_dm`, until decision 6 says otherwise.

**Isolation: three layers, all Dom's code except the innermost.**

| Layer | What it is | Rules |
|---|---|---|
| **The apps origin** | A second hostname, such as `apps.<your domain>`, served by its own small listener on its own port (`dom/web/plugin_pages.py`). It is a separate FastAPI app with no dashboard routes. | It never sees or sets a dashboard cookie, and it sets no cookies of its own. It refuses any request without a valid session. Its CSP is `default-src 'self'; script-src 'self' https://telegram.org; frame-src 'self'; frame-ancestors <dashboard origin> https://web.telegram.org`. |
| **The shell** | Dom's own page at `/p/<share>`. It loads Telegram's `telegram-web-app.js` only when opened as a Mini App. | It turns a ticket or `initData` into a session that lives only in memory. It loads the plugin's page and relays its calls. Plugin code never sees the session. |
| **The plugin frame** | An `<iframe sandbox="allow-scripts">` (without `allow-same-origin`, so its origin is opaque) built from `srcdoc`, with the page's CSS and JS inlined. | Its own CSP is `default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'; form-action 'none'`. It has no network, no storage, no popups and no top navigation. Its only way out is `postMessage` to the shell: `call(tool, args)` and `resize(height)`. |

**Each call the page makes** goes from the shell to `POST /api/call`, with the session in a header and the apps
origin checked. Dom then runs the same steps a tool call runs (`plugins/tools.py`): the scope check, the 4 KB
argument limit, `check_local_private_text`, the leak check for a network plugin, a fresh `approved_folder` check on
the hash, and the sandbox run. The page gets back the tool's text, which may be JSON for the page to parse, capped
at 16 KB. The runner runs one plugin process at a time (`_PROCESS`), so the shell retries `PluginBusy` with a
backoff. Pages are for small interactions, not live sync.

**Where a page shows.**
- **For the owner, on the dashboard.** The plugin's System page embeds the shell in a frame from the apps origin.
  The dashboard mints a single-use, 10-minute owner ticket for it, and the dashboard's CSP gains `frame-src <apps
  origin>`.
- **For the owner, in the DM.** An inline `web_app` button opens it as a Mini App. Telegram allows these buttons only
  in private chats. The owner is identified when Dom validates the `initData` user against `owner_id`.
- **For friends and groups.** When a plugin command runs in that chat, or Dom offers a page during his own turn
  there, Dom posts a message in that chat with a URL button. The button is a direct link,
  `t.me/<bot>/<app>?startapp=<share>`. That kind of link opens in any chat and passes `start_param`. Dom never posts
  a page into another chat; that is cross-chat work, and the rules of PR #240 apply. One-time setup: you register
  the Mini App with BotFather, pointing at the apps origin.

**How a friend is signed in.** Friends can't pass Google login, so the apps hostname gets no Cloudflare Access app,
or only a bypass policy. That makes it public (decision 5). Dom's own checks take Access's place:
1. **The share.** `<share>` is a random 128-bit id for a row in a new `plugin_shares` table. The row holds the
   plugin, the chat, the scope, who posted it, an expiry (7 days, or as long as the poll runs) and a revoked flag.
   The link carries no rights of its own.
2. **`initData`.** Dom validates it with the bot-token HMAC Telegram documents, and rejects it if `auth_date` is more
   than 10 minutes old. The validated `user.id` is the viewer.
3. **The chat binding.** For a group, the viewer must be a current member, checked with `getChatMember` and cached
   for 10 minutes. For a friend DM, the viewer must be that friend or the owner. The first open records the
   `chat_instance` from `initData`. A later open from a different `chat_instance` is refused, so a forwarded link
   does nothing in another chat.
4. **The live check.** The plugin must still be approved, the share's scope must still be among the page's scopes,
   and the chat must still be allowed. Disabling or deleting the plugin revokes its shares. Only "Stop sharing" or
   expiry ends a share. The page still shows whichever version is approved when it is opened.

Anything that fails returns a bare 403. The listener serves nothing without a session, so it gives no way to tell
which plugins or chats exist.

**What the page may know about the viewer:** the scope, whether the viewer is the owner, and a viewer id. The viewer
id is `HMAC(plugin, chat, user)`: stable within one chat, so a poll counts one vote per person, but different in
every other chat and plugin. The page gets no name, username, photo or language unless decision 6 adds the first
name. It gets no chat title, no history and nothing from memory. The plugin itself still sees only the arguments it
is given.

**Rate limits**, in code, per share:
- 30 calls a minute per viewer;
- 120 calls a minute per chat;
- 20 new sessions a minute per share;
- at most 5 live shares per chat.
Going over a limit returns 429 and is logged on the plugin's activity, the way command cooldowns are.

**Testing the page in the build pipeline.** A plugin with a page gets one more check, `page`, which runs inside the
existing `plugin` receipt check. A check container serves the real shell and page from the commit, offline. Its
`call` runs the plugin in the same container, using the self-test's sample calls. Chromium then loads it at phone
width (390 px) and at desktop width.
- **Recorded:** a screenshot at each width, attached to the receipt and the card.
- **Accessibility:** an axe-core run, using a pinned copy that ships with Dom's check image. Any `serious` or
  `critical` violation fails the check.
- **Must be clean:** no CSP violations or console errors, and no attempted network requests.

The build engine can also look at its page in the desktop browser during the build, through `serve`, like any app.
The receipt is still made only by the checks.

**Approval.** It is the same as for plugin code. The review page lists the page files as documents with diffs, shows
both screenshots and the axe summary, and adds a line for the page's scopes: "Friends in groups can open this page."
No page and no share works before you approve that hash.

## 8. Build plan

Each PR adds a `changelog.d/` fragment, passes CI including the `plugin-sandbox` job, and gets a check on Dominic Dev.
Dev runs on macOS, which has no Bubblewrap. So Dev checks everything up to the card, and the live plugin call is
covered by CI and decision 4.

| PR | Scope | Tests | Dominic Dev check |
|---|---|---|---|
| **0. Manifest lock** | `edit_file` and `write_file` refuse the manifest in a build; the reworded `BUILD_NOTE`; the restore at `close`; the `manifest_restored` receipt line. | The build fixture `rewrites-the-test-command` now ends with the manifest restored and the next build allowed; a test that the refusal names the path; a test that a commit still changing the file keeps today's rule. | Ask for a small web app that must bind 127.0.0.1. The receipt has no `manifest_changed`, and a second build starts. |
| **1. Plugin projects and receipt check** | The `plugin` manifest key and the fixed test command; `build_plugin`; `_dom` and `domtest` in the check container; the `plugin` check (validate, then the trial in Bubblewrap or a check container); receipt lines. No card yet. | Project and manifest unit tests; build fixtures for a passing plugin, a broken `plugin.toml`, a failing self-test, a missing `tests/` folder and a shipped `_dom`. In `test_plugin_sandbox.py`, the trial on a built plugin's bytes gives the same hash and result as `registry.draft`. | Start a plugin build for an offline "dice roller". The receipt shows tests pass and the trial passed, run in the check container. |
| **2. Receipt to card** | `done` leads to `proposals.create(source="build")` from the commit bytes; `draft_plugin` starts a build or holds a start card; the review page's build line, link and "not shipped" tests; turn ledger wording; the old one-reply path removed (decision 1). | A `done` build makes a card with the receipt's hash; a `partial` one makes none; bytes changed on disk make "Plugin changed"; Approve still needs the review; a tainted turn holds. | "Make me a plugin that rolls dice." Open the card, review, approve. The approved plugin then fails to run on macOS with the expected sandbox warning. |
| **3. Updates** | An update build on an existing plugin project; the card note "off while this waits"; Reject restores the approved snapshot with a hash check. | Update, approve, and the new hash goes live; update, reject, and the old hash is live again; a tampered snapshot is not restored. | Ask for a change to the dice roller. The diff shows on the review page. Reject it, and the old version is listed as approved again. |
| **4. Network plugins** | `sample_urls` fetched through the desktop browser before the cut; `fixtures/`; the offline receipt line; **Try it live** after review; Approve waits for a passing live check (decision 2); **Ask Dom to fix**. | Samples are capped, only public HTTPS, LAN refused, and the cut still holds after; the live check is refused before review and after 3 tries; Approve is blocked until the live check passes. | Ask for a public weather plugin with one sample URL. Tests use the fixture. The live check is refused on macOS with a clear reason. |
| **5. Pitches, in shadow** | The `plugin` noticing kind; the `plugin_gap` output; refused-tool counts; the Jev question; evidence checks; shadow rows only ("would have pitched"). | Jev fails closed; evidence must cover two or more days; group and friend-DM rows are never read; `declined_before` and `already_have` stop a pitch. | Ask Dev for bus times twice, on two days. After the night, the shadow row is there and no message was sent. |
| **6. Pitches, live** | The card with Build it, Not now and Not that; pacing; the Settings switch; "stop pitching plugins" in words with the intent check. | 1 a week, 1 open, the opener cap, nothing while away; Not that is passed to Jev; the switch is enforced in code. | Repeat PR 5's setup. One pitch arrives, Build it starts a build, and Not that on a second pitch stops a similar one. |

| **7. Page format and the page check** | `[page]` in the manifest; page files in the hash; the raised cap; `page` in `_surfaces`; the `page` check (an offline shell in a check container, screenshots at two widths, pinned axe-core); review page documents, screenshots and the scope line. Nothing is served yet. | Manifest limits, and a `.js` file with invisible characters is refused; a page fixture that fails axe, one that tries `fetch` (a CSP violation) and one that passes; the hash changes when only the page changes. | Build a "split the bill" plugin with a page. The card shows both screenshots and axe passing. |
| **8. Apps origin, for the owner** | The separate listener and shell; the frame with `srcdoc`; the `postMessage` relay; `/api/call` running the tool path; owner tickets from the dashboard; a `web_app` button in the owner DM; the `[plugins.pages]` config, off by default. | The listener has no dashboard routes and sets no cookies; the CSP headers are exact; a ticket is single-use and expires; calls outside the page's tools or scopes are refused; leak and private-text checks run; the dashboard still answers 403 to any request without auth. | On Dev's loopback apps port, open the page from the dashboard and from the DM button. It renders, and on macOS its calls say plugins are unavailable here. |
| **9. Sharing with friends** | `plugin_shares`; direct-link posts in that chat only; `initData` validation, membership checks and the `chat_instance` pin; viewer ids; rate limits; Stop sharing; revoking shares on disable or delete; the public hostname setup in the guide. | A bad HMAC, a stale `auth_date`, a non-member and a forwarded link all get a bare 403; viewer ids differ across chats; every limit returns 429; nothing reads another chat's data (a property test over the API); a share stops working when its plugin is disabled. | In the Dev group, a second account opens the page. A third account that isn't a member is refused. A link forwarded to another chat does nothing. |
| **10. Shared state** (only if decision 6 allows it) | Per-chat storage partitions for offline group and friend pages; the first name, if allowed. | One chat's partition is never readable from another; the 64 KB cap applies per partition; deleting the plugin deletes its partitions. | Run a two-person poll in the Dev group. Each account counts once, and another chat's copy of the poll starts empty. |

PRs 0 and 1 can be worked on at the same time. PR 2 needs PR 1. PRs 3 and 4 need PR 2. PRs 5 and 6 can start after
PR 2. Pages (PRs 7 to 10) start after A and B, in order. PR 9 also needs the owner's Cloudflare and BotFather setup.

## 9. Owner decisions

1. **Retire the one-reply plugin draft?** *Recommendation:* yes. Plugins are made only through builds, and when
   builds are off Dom says he can't make one. Keeping two paths means two levels of trust behind the same card.
2. **Must a network plugin pass a live check before Approve?** *Recommendation:* yes. It is one owner-tapped run of
   the reviewed self-test, at most 3 per version. Offline tests alone can't show that the real API still matches the
   saved samples.
3. **Pitch pace and evidence.** *Recommendation:* at most 1 pitch a week, and "Not that" silences a similar gap for 6
   months. Evidence comes from the owner DM only: what you asked for, and the names of tools that refused. It never
   comes from groups or friends' DMs.
4. **How to check a live plugin call, given Dev on macOS can't run plugins.** *Recommendation:* after `/update`, run
   a smoke check on the real Dom with a throwaway offline plugin. You approve it, call it once, and delete it. This
   follows the existing rule of a smoke check on the real Dom after an update, instead of setting up a Linux Dev
   host.
5. **May plugin pages have a public hostname?** Friends can't pass Cloudflare Access, so the apps hostname would
   have no Access app. Dom's own checks would guard it instead: shares, `initData`, membership, rate limits and a bare
   403. *Recommendation:* yes. Use a separate hostname, never a path on the dashboard's hostname, so plugin code never
   shares the dashboard's origin or cookies. Keep it off until you switch it on, and keep owner-only use working
   without it.
6. **What may a shared page keep and know?** *Recommendation:* let an offline group or friend page keep 64 KB of
   storage per chat, which a poll or a bill split needs. No chat could ever read another chat's storage. Show
   viewers only by the per-chat viewer id, with no names, at first. Add first names later if polls feel faceless.
   Network plugins stay owner-only, as they are today.
