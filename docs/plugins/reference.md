# Writing plugins

A plugin is a small folder of Python code that Dom runs in a sandbox. It can offer
four kinds of surface:

- **Tools** that Dom calls during a chat turn.
- **Slash commands** that people type in Telegram, such as `/weather Berlin`.
- **Dashboard panels** that show data on the dashboard's Plugins page.
- **A page**: a small web page of its own, opened from the Plugins page or shared into a chat (see [Pages](#pages)).

Dom makes plugins with a build in the owner DM (`draft_plugin` starts one; see
[Plugin builds](../guides/desktop.md)), or the owner places one under `<home>/plugins/<name>/`. A build's card comes
with the trial its check ran; staging a placed plugin runs an isolated trial. Live calls need
the owner to review the exact code on the dashboard and approve that version.
Any change to the files, including the commands, panels, tools, network access or storage declared in
`plugin.toml`, makes it a new version that needs a fresh review and approval.

## Files

A plugin holds `plugin.toml`, `main.py` and up to eight more Python files, 64 KB
in total, and, for a page, up to 5 more files under `page/`. Code uses the Python standard library and the `_dom` helper only.
This is the starter's `plugin.toml`:

```toml
name = "units"                 # [a-z][a-z0-9_]{1,31}, same as the folder
description = "Convert units"  # up to 200 characters
version = "1"
# Optional, and they must come before any [[...]] table:
# network = false              # true allows outgoing internet connections
# storage = false              # true lets an offline plugin keep one JSON blob
# secrets = []                 # up to 4 names of your saved secrets it may read
# timeout_seconds = 10         # 1 to 30, wall time and CPU time
# memory_mb = 64               # 16 to 256

[[tools]]
name = "length"
description = "Convert a length between units"
parameters = {type = "object", properties = {value = {type = "number"}, unit = {type = "string"}}}
scopes = ["owner_dm"]          # where Dom may call it: owner_dm, friend_dm, group

[[commands]]
name = "km"                    # typed as /km; [a-z][a-z0-9_]{0,31}
description = "Convert miles to kilometres"  # shown in the owner's / menu, up to 100 characters
scopes = ["owner_dm", "group"] # default ["owner_dm"]

[[panels]]
id = "summary"                 # [a-z][a-z0-9_]{0,31}
title = "Unit conversions"     # up to 80 characters
```

`main.py` decorates one function per declared name with `tool`, `command` or
`panel` from `_dom` and ends with `run()`. The complete starter is in
[`examples/plugins/units/`](examples/units/main.py); copy the folder to
`<home>/plugins/units/` to try it.

A plugin needs at least one tool, command, panel or page. Function names match the
declared names. A plugin can declare up to ten commands and five panels.

## Plugin storage

With `storage = true`, an offline plugin can import `load_storage` and
`save_storage` from `_dom`. `load_storage()` returns the current JSON value or
`None` on the first call. Pass the full replacement to `save_storage(value)`.
Dom limits the JSON to 64 KiB of UTF-8 and 100 levels of objects or arrays.
The replacement is saved after the sandbox finishes and returns a valid response.
Each chat the plugin's tools or page are used in has a blob of its own, starting
empty, and a call only ever gets the blob of the chat it came from. The owner's
DM and the panels share one blob. A storage plugin's commands must be scoped to
`owner_dm`; its tools and page may be offered in friends' DMs and groups. The
blobs carry across approved versions, and deleting the plugin, or forgetting a
chat, deletes them. The database stays outside the sandbox.

## Saved secrets

A plugin that needs an API key or a token never has it in its code, and Dom never passes it as an argument. The
plugin names up to four of your saved secrets in `plugin.toml`, such as `secrets = ["bus-api-key"]`, and reads each
one with `secret("bus-api-key")` from `_dom`. It gets the value, or `None` when the secret is not declared, not
saved, shorter than 8 characters, or no longer allowed. Save a secret with the secure entry card: Dom's
`request_secret`, or the **Save** button on the plugin's card or review page, which saves it under exactly the name the
plugin uses. Spaces and line breaks at the ends of a pasted value are dropped when it is saved, and when it is handed
over.

- **Approval.** The card and the review page each have a line "Uses your saved secret: bus-api-key", with "not set"
  until it is saved, or "too short (needs 8+ characters)" when the saved value is never handed over; **Save** replaces
  it. A network plugin's card also says it can send your saved secret anywhere on the internet. Approving that exact version makes one allowance per secret, for that plugin. Adding a secret,
  or removing one, is a change to what the plugin declares, so it is a new version that needs your review again, and
  approving a version that no longer declares a secret removes its allowance.
- **Taking it back.** Settings → Access lists each allowance. **Remove** stops the next call from getting the value.
  Deleting the secret or the plugin removes its allowances.
- **At call time.** Dom's own code reads the value and adds it to the request line the plugin receives. It is never
  a tool argument and never in the tool list, so no model sees it. Only a tool call in your own DM, on your own turn,
  a `/command` you typed yourself in your DM, and a panel you open on the dashboard get it. A `/command` you forwarded,
  sent through an inline bot or that quotes another chat does not run: type it yourself.
- **Outside content stops it.** A reply that read outside content can't run a plugin that uses a saved secret.
  Outside content is anything you did not write yourself: web pages, mail, files, any plugin's result, *including this
  plugin's own earlier result in the same reply*, any message still in the chat window that you forwarded, sent through
  an inline bot or that quotes another chat, and any media you sent other than a voice or round video message while it
  is among the chat window's last 12 lines or Dom hasn't replied since; in a side thread, the main-chat lines it quotes count too
  ([Outside content](../concepts/privacy.md#outside-content)). Asking again doesn't help while that is still in the
  chat, so Dom tells you why and what works: type the plugin's `/command` yourself or open its panel on the dashboard;
  after a photo or file, a few more messages; after a forward or a quote, `/fresh`. So a plugin that uses a saved secret should
  do its whole job in one call and return everything the reply needs, rather than offer a lookup tool and a second
  tool that acts on what the first returned.
- **On the way back.** Dom replaces the value in the plugin's result, its error, anything it saves to storage and
  Dom's own log lines with `[redacted]`, raw and in its JSON-escaped, URL-encoded (either hex case), HTML-escaped and
  base64 forms, the same forms the debug tracer removes. A failed plugin's error output is scrubbed before it is cut
  to the 500 characters the log keeps.
- **Trials and checks.** A trial, a live check, a build's checks and its page check get the fixed fake value
  `not-a-real-secret-dom-trial`, never yours. `domtest` in a plugin project's tests hands it out too.
- **Who may declare one.** A plugin that uses a saved secret offers its tools, commands and page in your DM only.

The approved code does see the value while it runs: that is the trust you give by approving that exact version, as
with a saved login typed into the desktop browser. A plugin could still send the value somewhere in a form Dom does
not recognise, such as reversed or encrypted. Review what it does with it, and where a network plugin sends it.

## Trial runs

Define a zero-argument function decorated with `self_test` from `_dom` to run
checks on staging. Return a short string or `None` on success and raise an
exception on failure. If there is no self-test, Dom tries the first declared
panel, command or tool in that order. A command receives empty text and its
first scope. A tool receives an empty argument object.

The trial uses the live sandbox limits with networking off and empty, disposable
storage. The owner's approval card and the Plugins page show the result and
elapsed time. Approval remains available while a trial is pending or after it
fails. Refresh the Plugins page to see the latest result.

A network plugin also needs a **live check** before it can be approved. After
the owner reads its code, **Try it live** on its review page runs its self-test
once with the network on, with the same limits and network guard as a live call.
Only the self-test runs: a plugin without one has nothing to try live and cannot
be approved. Each version gets at most 3 tries, and they stay used whatever
happens to its review. Approve waits for a pass from the review that stands now:
**Review again** clears the result, and a check still running from an earlier
review stores nothing. If a check
fails, **Ask Dom to fix** starts an update build, with what the check said passed
along as data. A network plugin's self-test must also pass offline, because its
build and its first trial have no internet.

`online()` from `_dom` is true only during the live check. A network plugin's self-test should then fetch from the
real address it uses and check the answer, and check a saved sample otherwise; in a plugin project's tests,
`domtest.call("self_test", online=True, web={...})` tries that branch on saved pages. A pass shows only that the
self-test didn't fail online: it proves a real fetch only if the self-test makes one when `online()` is true, so look
for that when you review the code. Saved secrets get the fake value in the live check too, so a pass never proves your
key works.

## Commands

- The function receives `text`, everything after `/name` with outer spaces
  removed (at most 1024 characters), and `scope`: `owner_dm`, `friend_dm` or
  `group`. Nothing else is sent: no chat ID, no sender, no names, no history.
- It returns plain text. Dom drops control and invisible characters, cuts the
  reply to 2000 characters and sends it without Markdown, HTML or link
  previews. Neither the command nor the reply is added to chat history, so a
  plugin's output never becomes part of Dom's prompt.
- A command runs only in a chat whose scope it declares, in an approved chat,
  for a human sender. Messages from bots and channels never trigger one.
- While Dom is asleep, a command in a group or friend DM does not run: it is an
  ordinary message Dom sees when Dom wakes. In the owner's DM it runs, and then Dom
  adds one line in Dom's own voice about being woken (grumpy if it could have
  waited). That line is composed from the command's name and arguments only,
  never the plugin's output, and Dom goes back to sleep.
- Core commands win. Names such as `status`, `claim`, `desktop`, `update`,
  `start` and `help` are reserved. Two plugins cannot declare the same command:
  a draft that would collide is refused, and if two approved plugins on disk
  still collide, neither offers it.
- Outside the owner DM a chat can run one plugin command every 10 seconds.
  Extra commands in that window are ignored without a reply.
- Network plugins can only declare `owner_dm` commands, like their tools.
- Approved `owner_dm` commands follow the seven shortcuts in the owner's Telegram
  `/` menu, up to 100 entries in total. The owner's `/help` lists them all.
  Dom shows no menu in other chats, so commands for friends and groups are typed by name.

## Panels

- The function takes no arguments and returns an object with only these keys:

  | Key | Shape | Limits |
  | --- | --- | --- |
  | `title` | string | 120 characters, one line |
  | `paragraphs` | list of strings | 10 paragraphs of 1000 characters |
  | `items` | list of `[key, value]` | 30 pairs; key 80, value 500 characters |
  | `table` | `{"columns": [...], "rows": [[...], ...]}` | 8 columns, 50 rows, 200 characters a cell |

  Values and cells may be strings or finite numbers. Anything else, including
  unknown keys, booleans, nested objects and invisible characters, is refused and
  the panel shows an error. Dom never tries to clean bad data.
- The dashboard renders the data itself, as text. A plugin cannot send HTML,
  CSS or JavaScript to the dashboard: markup in a value is shown as text.
- Panels load after the page, one request per panel, so a slow plugin never
  delays the dashboard. Each load and each Refresh runs the plugin once.

## Pages

Declare a `[page]` table after the top-level keys. Choose a custom page or a
[trusted image template](#requesting-fields-from-a-private-preview).
For a custom page put up to 5 files directly under `page/` (`.html`, `.css`, `.js`, `.svg`; 256 KB
in all). They are reviewed and hashed with the code.

```toml
[page]
entry = "page/index.html"      # an .html file directly under page/
title = "Unit converter"       # up to 80 characters
scopes = ["owner_dm"]          # owner_dm, friend_dm, group; default ["owner_dm"]
# send = false                 # true lets the page post a file it made into its chat
# uploads = false              # custom pages must leave this off
```

- Dom inlines the page's own CSS, JS and SVG files by name and shows it in a
  sandboxed frame with no network, no storage and no popups. Frames, objects,
  embeds, declarative shadow roots and WebRTC are refused.
- The page's only way out is `await dom.call(tool, args)`, which runs one of the
  plugin's own tools allowed in the viewer's chat and resolves to the tool's
  text. `dom.viewer` holds the scope, whether the viewer is the owner, and an id
  that differs per plugin and chat, once the `dom:ready` event fires.
- With `send = true`, `await dom.send(file, options)` posts a PNG, JPEG, PDF or
  CSV of up to 2 MB the page made into the viewer's own chat, with a caption of up
  to 200 characters, only after the viewer taps **Post** in Dom's own bar. Dom
  rebuilds the file without its metadata and holds it back when it matches a
  private note or the chat's leak check flags it.
- A network plugin's page, like its tools, is offered in the owner DM only.
- A build that makes a page checks it in a browser with no network at 390 and
  1280 px wide. A console error, an attempted network request, a page that stops
  answering or a serious accessibility finding (axe-core) fails the build. Give
  the page an `html lang`, a title and a `main` landmark.
- An explicit `run_checks` runs the browser checks afresh. When they pass, the next
  `finish` on that attempt can reuse the result if the plugin files and requested page
  are identical and there has been no revision. Dom still runs the project tests,
  loads the plugin and runs its trial. The committed version gets a separate browser check.

Pages are served only when [`[plugins.pages]`](../reference/configuration.md)
is on, on a public hostname of their own that is not the dashboard's. The
Plugins page then has **Open page** for a page offered in your DM, with a
single-use link that lasts 10 minutes. With `mini_app` set, Dom can share a
page into a chat as a button that opens it as a Telegram Mini App for 7 days;
the Plugins page lists shared pages with **Stop sharing**.

Under **Settings → Plugins → Shared pages**, the owner can also open a
live group page in a new tab. Dom checks that the group is approved and asks
Telegram to confirm membership on each dashboard launch. The page names
the group and uses the same records and viewer identity as the Mini App.
Edits are visible to the group. Stopping the share ends access from both
places. Friend DMs stay private.

### Requesting fields from a private preview

With `uploads = true`, Dom renders the entire page. Omit `entry`, `send`
and all files under `page/`. The loader rejects custom page files and
`send = true`. There is no plugin frame, generated HTML, script or file
bridge. Previously approved upload pages with custom code need rebuilding.

The **Private image preview** accepts JPEG, PNG or WebP up to 5 MB. Decoding
and preview happen on the viewer's device. Neither file bytes nor metadata
(name, format, size, EXIF) reach the server, the plugin or a model. Entry is
manual. There is no OCR or PDF preview. Legacy file storage and binary posting
routes refuse template sessions. Older stored files keep their 30-day expiry.

For an equipment inventory, declare the following form and table. Both tools
must be offered in every scope of the page.

```toml
[page]
title = "Equipment"
scopes = ["group"]
uploads = true
read = "inventory"
submit = "save_item"
fields = [
  {name = "item", type = "text", limit = 80},
  {name = "quantity", type = "integer", limit = 999},
  {name = "unit_price", type = "money", limit = 50000}
]
columns = ["Equipment", "Delivery"]
```

- Omit fields and tools for preview alone. Use up to 12 distinct field names.
  Text takes 1 to 200 characters. Integer and money fields take nonnegative
  whole numbers up to the declared limit (at most 999,999,999). Money is
  entered in cents by default. Values arrive as strings in declaration order.
- For a shared money list, set `list_total = "unit_price"` in `[page]` when
  the request names `unit_price` as the money field to sum. Use one currency
  for that field. All money fields on that page take decimal units with a dot
  and up to two decimal digits. The review shows decimal units and the named
  audience. Limits, confirmed tool arguments and saved values use whole
  cents. For example, entering `3.50` sends the string `"350"`.
- The viewer can edit the values before reviewing the exact strings, plugin
  name, audience and target record. **Cancel** sends nothing. **Confirm and
  save** authorizes one submission in this viewer's page session for 60 seconds.
  Dom validates the tool, schema, values and record binding on the server.
  The server generates the operation ID and resolves the selected row and
  revision from its own session. A retry requires confirmation and reuses
  the operation ID for the identical draft.
- For records, `read` takes no arguments. Both tools return JSON containing
  the current `records` array and an optional `message` on rejection. Use a
  stable positive decimal string ID up to 16 digits or 32 lowercase hexadecimal
  digits. Each row contains `revision` and `values` as described below.
  Without `columns`, Dom shows the values separated by spaces. With up to 12
  distinct column labels, each row also supplies matching integer `amounts`
  in cents. For `[1200, 300]` the example displays `Equipment: 1200 Delivery: 300`
  and a separate total of 1500 cents. Dom treats labels and results as text.
  With `list_total`, both tools return the full list newest first. Dom shows
  field labels next to their values and calculates the list total from the
  one declared field. Without `list_total`, any declared columns retain their
  per-record `Total: N cents` footer.
- The template supplies **Save**, **Edit** and **Refresh**. The plugin supplies
  business rules, storage, retry deduplication and revision checks. Confirmed
  fields can be stored and shared with the named audience by that plugin.

### Editable group records

For a plugin without a page, call `draft_plugin` directly. Skip
`page_capabilities` and omit `page`. To explicitly remove a prior page,
use `"page": {"none": true}`.

For a Mini App in the owner DM, use `page_capabilities` before drafting. Give the scope, state
(`none`, `counter`, `records` or `other`) and image intake (`none`, `picker` or
`parse`). The check starts no build. It applies to one matching draft in the
same owner turn for up to five minutes. For manual entry from an image use
the trusted template described above. Counter buttons require a custom page and cannot be combined with this template.

For `draft_plugin`, put the requested behavior in the brief and give synthetic
examples in `page`. For example, a group tracking equipment could use this:

```json
{
  "scope": "group",
  "shared_state": true,
  "records": {
    "fields": ["item", "quantity"],
    "create": {"values": ["Chair", "3"], "row": "Chair: 3"},
    "edit": {"values": ["Chair", "4"], "row": "Chair: 4"},
    "other": {"values": ["Table", "1"], "row": "Table: 1"},
    "reject": [{"values": ["Chair", "-1"], "message": "Check quantity"}]
  }
}
```

Use 1 to 12 lowercase field names and distinct inputs for each case. Give
the exact visible result including any calculations. Include up to five
rejected examples with the warning each should show. These examples travel
with the build through retries and reapproval. Omit `image_intake` unless
the request needs it. Use `"image_intake": "picker"` for local preview and manual entry.

For a decimal expense list, use the trusted template with `uploads = true`
even for manual entry alone. Set the same requested field in
`[page].list_total` and `page.records.list_total`. For a new draft with
one amount and plain text fields, give just the ordered fields and the
requested sum in `page.records`.

```json
{"fields": ["item", "amount"], "list_total": "amount"}
```

Dom generates distinct synthetic examples for creation, editing and a
second group before approval. It stores the full examples with the build.
If fields have special constraints, supply a complete set of examples
instead. Dom checks any examples you supply and never fills in a partial
set. A full `page.records` object can look like this.

```json
{
  "fields": ["item", "amount"],
  "list_total": "amount",
  "create": {"input": ["Tea", "3.50"], "values": ["Tea", "350"], "row": "item: Tea amount: 3.50 units"},
  "edit": {"input": ["Tea", "3.75"], "values": ["Tea", "375"], "row": "item: Tea amount: 3.75 units"},
  "other": {"input": ["Toast", "2.00"], "values": ["Toast", "200"], "row": "item: Toast amount: 2.00 units"}
}
```

The snippet is the `page.records` object. Dom types `input`, compares `values` with the confirmed payload
and stored record, and sums the expected cents in the named field to check
the visible total. The check adds the `other` example both in the first group
and separately in the isolated group. For these specs, keep the storage array
in insertion order and return the list newest first on both read and save.
For any `reject` examples, put the input to type in `values` and give the exact warning.

For a trusted template with `list_total`, Dom fills in the form's exact wording for blank
fields and malformed decimal amounts before you approve the draft. The approved check stays
fixed. If an older draft expects an incompatible warning, ask for a fresh draft.

For custom pages, the check fills visible inputs, textareas or dropdowns by `name`, presses **Save** and
**Edit**, and reads one visible `[data-record]` result per row with controls
outside it. Show warnings in `[data-message]`. Dom supplies this markup for templates.

For a custom list with fixed choices, declare them in `page.records.choices`.
For example, a reading list can use `[{"field":"status","options":["Unread","Read"]}]`.
Use a labeled single `<select name="status">` with those two values in that order.
The visible option labels and values must match exactly. Restore the selection on **Edit**.
In the save tool, reject any unlisted value on creation or edit. Return a JSON object
with a nonempty `message` and leave storage unchanged. Dom checks both paths directly.

A list can declare up to four such fields, each with two to eight distinct options
of up to 40 characters. Use a listed value in every example, including examples
that test validation of other fields. Only declare choices when the request defines
a fixed set. Image intake and money templates keep their own controls.

Custom lists display records in creation order by default. To show unread books first,
for example, set `page.records.show_first` to `{"field":"status","value":"Unread"}`.
Include both matching and nonmatching values in the three saved examples. Display exact
matches first and keep creation order within each group. Sort a copy on every render,
including after an edit, a conflict or a reload. Keep each **Edit** button next to its
row and identify the record by ID. The stored array stays in creation order.
This option applies only to custom pages without image intake or a list total.

For both page types, store a `records` array in the
per-chat blob. Each record needs a stable string `id`, integer `revision`
starting at 1 and `values` in field order as strings. Additional keys are fine.
Pass the tool a unique string `op`, the record ID as `key` (empty for a new
row), `revision` (0 for a new row) and `values`. On a dropped answer, retry
the identical operation with the same ID. Check the
revision in the tool before writing. A stale edit must show `revision conflict`,
refresh the saved result and leave the draft in the form.

Dom compares the visible results and actual stored rows, reopens both viewers
and checks a second group separately. The receipt reports which checks ran.
This covers the supplied examples. The plugin's own tests should cover other
inputs and domain rules.

### Measuring page acceptance locally

From a development checkout with headless Chromium, run these synthetic cases
one at a time. The tests use disposable storage, a local plugin subprocess and
a browser on loopback. They exercise the second viewer, group isolation and
the retry after a lost write response.

```sh
DOM_REQUIRE_BROWSER=1 .venv/bin/python -m pytest -n 0 -q -s tests/test_plugin_acceptance.py \
  -k 'reference_tally or editable_records_from_confirmed_fields or expense_list_accepts_decimal_input or late_reply or template_click'
```

The timing report gives seconds for the first sample and the median of later
samples in that browser. The first open uses a fresh profile. Every plugin call
still starts its own subprocess. The measurements exclude the rest of the build.

- `open`, `press` and `confirm` include the time for the page to settle. Only a
  Save that opens the confirmation sheet adds a separate `confirm` step. The
  custom records example has 18 waits, with no confirmation sheet. The expenses
  template has 21 settling steps, including six confirmations.
- `storage_reply` measures a browser call through the plugin and back to the
  helper, including the storage exchange. It excludes direct backend probes.
  `confirm_reply` measures the separate approval token exchange.
- `quiet` measures the final uninterrupted idle period inside each `settle`.
  A late reply restarts the wait. In Dom's built-in form, Edit fills in fields
  and Save opens a confirmation sheet. These clicks finish synchronously. The
  helper drains browser events and records zero quiet time unless a call
  overlaps the click. Confirmation, other controls and custom pages still get
  the full wait. These durations overlap the actions above, so use `total` for
  elapsed time.
- `teardown` covers the browser and local server. `runner_stop` measures the
  subsequent helper cleanup.

Timing is opt-in. Only the test harness receives the duration samples.
The acceptance verdict and build receipt contain no timing report.

## Limits shared by every surface

Tools, commands and panels run the same way:

- In a Bubblewrap sandbox with an empty environment, no access to Dom's home,
  a read-only `/plugin`, an 8 MB `/tmp`, no new processes, restricted system
  calls and no network at all.
- Network access only if the manifest asks for it and the owner approved, and
  then never this host's own network, which reaches your LAN: a network plugin's
  calls run in the container below on every host, the Pi included. Where Docker
  or the plugin network is missing, network plugins are unavailable, with the
  reason on `dom doctor`'s `network plugins` line; offline plugins still run.
- Where there is no Bubblewrap (a Mac), every call, and elsewhere every network
  call, runs in a fresh Docker
  container from a pinned Python image: read-only, as user 65534, no
  capabilities, no new privileges, the manifest's memory, one CPU, at most 8
  processes and the same 8 MB `/tmp`. Its seccomp profile refuses what
  Bubblewrap's filter refuses, by name: no new processes or threads, no
  listening, the same hardened calls, and no socket at all offline, only
  internet sockets online. Only the approved files (hashed again after they are
  copied) and Dom's `_dom` helper are mounted, read-only. An offline plugin gets
  no network; a network plugin joins the [plugin network](../guides/desktop.md#docker-desktop-on-a-mac),
  which reaches the internet but not your LAN, this computer, the desktop or
  another plugin. Dom proves that from inside a container before network
  calls and refuses them until it holds; a proof is reused for a minute on the
  same bridge, so a call may run up to a minute plus its own timeout after the
  last proof. IPv6 is off in every plugin container.
  The container is removed after every call, and after a timeout. If Dom itself
  dies mid-call, the plugin's alarm ends the container a few seconds after its
  timeout, unless the plugin cancels the alarm; each container also carries a
  deadline, and the next call or self-test of any Dom with the same home removes
  containers past theirs, never one a live call may still be waiting for. Offline
  plugins on a Mac need only Docker; network plugins, on any host, also need the
  plugin network and its firewall (`dom desktop-setup`) and a `[desktop]
  lan_probes` target that answers. On the Pi, Dom never pulls the plugin image:
  pull it yourself ([Network plugins on the Pi](../guides/desktop.md#network-plugins-on-the-pi)
  lists every step). On a Mac, Dom fetches it in the background on first use.
  Each network call starts a container, which adds a second or two; the first
  call after a proof has lapsed also runs the proof, a second container that
  waits out its probe timeout (3 seconds) on top.
- The container is a weaker wall than Bubblewrap, in ways Dom cannot close:
  the image is a full Debian with shells and tools (the plugin can't fork, so
  it can't run one alongside itself, but `execve` works, as under Bubblewrap,
  and they are there to read); the
  plugin shares the VM's kernel with every other container; the limits are
  Docker's, enforced by Docker Desktop's VM, so a fault in Docker or its VM is
  a fault in the sandbox; and Docker's daemon, not Dom, starts the container,
  so Dom trusts that Docker applied what it asked for. The self-test checks
  the result from inside (user, read-only root, no capabilities, seccomp on,
  no fork, no unix or offline internet sockets, no route out, and `clone3`,
  `socketpair`, `io_uring_setup` and `listen` refused by number, in case
  Docker's seccomp library skipped a name it does not know) before any plugin
  runs.
- Live calls run the exact approved bytes. Dom re-reads and re-hashes the files
  before every live call. Trials run the exact staged bytes.
- One plugin process at a time. A call while another plugin runs gets "busy"
  instead of waiting.
- The manifest's `timeout_seconds` and `memory_mb`, 16 KB of output, 1 MB files
  and 32 open files.

## Security notes

These are the risks considered for commands and panels, and what Dom does.

- **Injection through command text.** The text is user input. It reaches the
  plugin as a JSON string inside one JSON line, so it cannot change the request.
  It is screened for instance credentials and verbatim lines of the owner's
  private notes before it is sent. What the plugin does with it is the plugin's
  code, which the owner reviewed.
- **Injection through replies.** Replies go out as plain text with no parse mode
  and no link previews, after control and bidirectional-override characters are
  removed. They are not stored in chat history, so plugin output cannot steer
  Dom's later turns.
- **Injection through panel data.** Panels are data only, checked against a
  strict schema and returned as data that the app shows as text. Plugins have no way to add markup,
  styles, scripts, links or images to the dashboard.
- **Cross-site requests.** Running a panel is a POST, so it needs the same
  same-origin JSON request as every other dashboard action. A link or image on
  another site cannot make Dom run a plugin.
- **Context leaks.** Commands get the text and the scope only. Panels get
  nothing. Neither sees chat IDs, people, notes, memory, transcripts or secrets.
  A network plugin could send what it receives elsewhere, which is why its
  commands are limited to the owner DM.
- **Resource use.** Every call has the sandbox limits above. Outside the owner
  DM a chat can trigger at most one command every 10 seconds, so a busy group
  cannot keep the sandbox or Telegram's rate limits occupied.
- **Shadowing.** Core commands are handled before plugin commands, reserved
  names are refused in the manifest, and colliding plugin commands are dropped.
- **Unnoticed widening.** The declared surfaces are part of the hashed
  `plugin.toml`. Adding a command, widening its scopes, adding a panel or
  declaring a saved secret is a new version that needs a fresh review, and the
  review page says when the declared surfaces changed since the approved version.

## Retiring and deleting plugins

- **Retire (disable).** From the Plugins page on the dashboard or `/plugins` in
  the owner DM, retiring a plugin marks it disabled, keeps its files on disk,
  removes its Telegram commands from the owner's `/` menu, hides its dashboard
  panels, and stops Dom from offering its tools.
- **Delete.** Deleting a plugin (with confirmation from the Plugins page or
  `/plugins`) refuses if the plugin is currently mid-call or changed since
  confirmation, moves the plugin folder and writes its database rows and stored
  state into `<backups>/deleted/`, removes the database row and stored state,
  settles any pending proposal for it, refreshes the Telegram command menu
  (retrying on the next background tick if Telegram fails), and records an
  owner event.
