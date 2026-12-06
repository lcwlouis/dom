# Dom builds things: a design proposal

Status: draft for the owner, 2026-12-06. Docs only, nothing built yet.

> The owner wants Dom, a "software persona", to have coding-agent abilities and the agency to use them, and is fine
> with all three routes: coding tools in Dom's own worker, a subscription coding agent inside his sandbox, and a light
> harness like pi inside his sandbox. Whatever he builds should show up on his own desktop, so he can check it out
> himself.

This proposal fits the three routes into one shape: **one build slot, three engines**. Every build, whoever does the
typing, has the same project folder, the same limits, the same receipt and the same place to be seen.

## What Dom has today

| Piece | What it does now |
|---|---|
| Desktop sandbox (`dom/desktop/`) | A container with a browser and `run_shell`, `run_python`, `read_file`, `write_file`, for owner tasks only. Limits from #216: 50 steps, 20 minutes, a loop guard, and an honest `done`/`partial`/`blocked` finish. LAN is blocked; the internet is open. |
| Own work (`dom/selfwork.py`) | One small reading task a night in its own `self-work` container: browser only, no shell, no workspace mount, no logins, sites limited to the plan and its searches. |
| Shared workspace (`dom/workspace.py`) | `<home>/workspace`, mounted at `/workspace` in the owner's container and shown on the dashboard's Files page. |
| ACP agents (`dom/acp.py`) | Claude Code and Codex used as **tool-less text models** for escalation and drafting, owner DM only. Attachments are stripped (`modalities.prepare(messages, frozenset())`). Off on the real Dom. Usage rows have kind `subscription` and cost $0. |
| T3 Code bridge (`dom/t3/`) | Read-only; anything Dom sends needs the owner's tap. |
| Turn ledger (`dom/turn_ledger.py`) | Dom's reply may only say a thing is done when a tool outcome says so. |

The gap: Dom can run a script, but he has no projects that persist, no way to edit code precisely, no tests, no way
to run what he made and look at it, and no self-directed coding at all.

## 1. The shape: one build slot, three engines

A **build** is a task on a project. It always has:

- **A project**: a git repo under `<home>/projects/`, with a small `dom-project.toml` (name, one-line why, test
  command, run command, port). Dom's own projects live in `projects/own/`; things the owner asked for live in
  `projects/owner/`.
- **A brief and a budget** in code, as desktop tasks have today.
- **An engine** that does the typing:

| Engine | What it is | Model | Used for |
|---|---|---|---|
| **A. Dom's hands** | The desktop worker with new coding tools | Dom's own chain (local model first) | The default: small builds, every build night, owner-asked tweaks |
| **B. Subscription agent** | Claude Code or Codex over ACP, **tools on**, running inside a coder container | The owner's subscription | Bigger owner-asked work: a new app, a refactor, a hard bug |
| **C. Light harness (pi)** | pi inside the same coder container | Dom's local model, through Dom's caps | Only if a spike shows it beats engine A on the local model |

- **A receipt** (section 3) written by Dom's code from checks it ran itself, never from the engine's claim.
- **A place to be seen**: the desktop viewer while it runs; Files, Library and Own work afterwards (section 4).

Dom, the persona, never types code in chat turns. In a chat he decides to start a build (or the owner asks), and a
build runs in the background like a desktop task. He talks about it afterwards from the receipt.

### Engine A: coding tools in Dom's worker

New worker tools, all running inside the container:

- `edit_file`: exact text replacement (old text must match once), so small models don't rewrite whole files.
- `search_files`: ripgrep over the project, results capped and fenced as untrusted.
- `git`: local subcommands only (`status`, `diff`, `log`, `add`, `commit`, `checkout`, `branch`, `restore`). No
  `remote`, `push`, `fetch`, `clone` or `config` of credentials; the tool refuses them by name.
- `run_tests`: runs the manifest's test command with a time limit and returns exit code and the tail of the output.
- `serve` and `stop_server`: start the manifest's run command bound to `127.0.0.1:<port>` inside the container, wait
  until it answers, then the browser may open `http://localhost:<port>`. The browser's site rules gain one exception:
  the container's own localhost on the declared port.

The existing `run_shell`, `read_file`, `write_file`, `look` and `save_screenshot` stay. Tool errors name the bad
argument. Old tool results are pruned before any budget is raised past 50 steps.

### Engine B: a subscription agent with tools on, in a coder container

A new **coder container**, a sibling of `self-work` and `guest`:

- It mounts **only** the one project folder it is working on, at `/project`. Not the workspace, not the home.
- It has **no browser** and **no internet**. Its only way out is one port to a **model proxy** on the Dom host
  (section 2). Web content enters a project only through Dom's browser, as files he wrote.
- Dom launches the agent with `docker exec -i` instead of `ssh` (the ACP client already supports a remote host; this
  is a third launch kind). One process per build, as today.
- The agent's own web tools stay off (Claude: no WebFetch or WebSearch, no MCP servers, no settings files; Codex:
  web search disabled, sandbox `workspace-write`). Edits and shell are allowed, because the container is the boundary.
- Every `session/request_permission` is answered by policy: allow file edits and commands inside `/project`; refuse
  anything else.
- Dom watches the `session/update` stream: each tool call counts as a step, so the same step limit and loop guard from
  #216 apply. A wall-clock limit cancels the session and kills the process group, as today.

**First option to test for the coder container: Docker Sandboxes** (owner, 2026-12-06). Docker's `sbx` runs a
coding agent (for example `sbx run claude`) in a microVM with its own kernel, Docker engine, files and network, and
adds API keys from outside the VM. That covers most of the coder container and the credential proxy above, with a
stronger boundary than a shared-kernel container. Before phase 5 builds its own container, test whether it:

- runs where engine B will run (the Pi is arm64 Linux with KVM; the M1 Max and this MacBook use Hypervisor.framework),
  and what one VM costs in memory;
- can be driven over ACP by Dom's client (stdio in and out, one process per build) and keeps the agent's own web tools
  off;
- can be limited to the model vendor's address. Docker's own docs warn that a broad allowlisted domain can still carry
  data out;
- records the calls, tokens and minutes section 2 needs, or lets Dom's proxy see them.

If it fails any of these, build the coder container described above. It does not replace Dom's desktop container,
whose browser, viewer and sandbox API are our own.

### Engine C: pi, only behind a spike

pi has no sandbox, no loop guard and no step cap of its own, and its model calls would skip Dom's caps. So it never
runs on the host. If tried at all, it runs in the coder container, pointed at the model proxy (which enforces caps),
with context files off and a guard extension for turns. It is adopted only if a one-day spike on the local model shows
it finishes more small coding tasks than engine A without more false "done" claims. Otherwise Dom borrows its good ideas
(exact-replace edit, pruning) into engine A and drops it.

### Vision for ACP agents

Independent of building, and small:

- On `initialize`, read `agentCapabilities.promptCapabilities.image`. Cache it per agent (as the vision probe for
  OpenAI-style servers is cached), and recheck when the agent's version changes.
- When it is true, keep images (`modalities.prepare(messages, frozenset({"image"}))`) and send the prompt as text
  blocks with `{"type": "image", "mimeType": ..., "data": ...}` blocks where the images were. Cap the count (4) and
  size, and keep the existing description fallback when the flag is false or a send fails.
- This lets an escalated owner-DM turn see a photo, and lets engine B see a screenshot of what it built.

## 2. Limits and cost

**Engine A** uses the limits that already exist: owner tasks 50 steps and 20 minutes with the "keep going?" card;
build nights use self-work's plan-chosen budgets (at most 40 steps and 30 minutes), no card. The loop guard and honest
outcome apply unchanged. Local model calls are free; a paid fallback counts against the desktop spend cap as today.

**Subscription usage is not free, it is just unpriced.** Today each ACP call writes a `subscription` row with cost $0,
which is right for spend caps but invisible as usage, and Dom's use eats into the owner's own plan limits. So:

- A **model proxy** on the Dom host is the coder container's only exit. It adds the credentials (so the container holds
  none), forwards to the vendor (B) or to Dom's model chain (C), and records each request with its token counts. The
  usage page shows subscription calls, tokens and minutes beside dollars.
- **Subscription caps** in config, checked by the proxy and the launcher: minutes of engine B per day (proposed 60),
  builds per day (proposed 3), and a per-build wall clock (proposed 20 minutes, extendable once by card).
- **Build nights never use the subscription** unless the owner says otherwise (question 2).
- Engine C's calls go through the proxy into `llm.py`, so its spend checks, fallback, redaction and traces apply.

Whether each subscription CLI works through a credential-adding proxy is unproven; it is the first thing phase 4
checks. If one does not, see question 1.

## 3. Done means done

The engine's last words are a claim. The receipt is what Dom's code checked after the engine stopped:

| Receipt says | Only when |
|---|---|
| **Built** | A new commit exists in the project repo, made by the harness after the run, with its diff size. No commit: nothing was built. |
| **Tests pass** | The harness itself ran the manifest's test command after the engine finished, in a clean shell, and it exited 0. The receipt keeps the command, exit code, duration and output tail. A project with no test command can never say "tests pass". |
| **Runs** | The harness started the run command, the port answered with a success status, and a screenshot was saved. |
| **Looks right** | Never claimed by code. Dom may say what he sees in the screenshot, marked as his own impression. |

- The outcome is `done` only when the brief's required checks pass (a brief says which: "build and test", "build and
  run"). Otherwise `partial` or `blocked`, with the engine's own explanation kept beside it, unchecked.
- Tests the engine changed in this run are listed on the receipt, so "tests pass" after deleting tests is visible.
- The turn ledger treats a build like a desktop task: Dom's chat reply may say "built it" or "tests pass" only when
  the receipt does, and says "still running" while it runs.

## 4. Owner visibility: Dom's own desktop

The owner's idea is the centre of this: the work lives on Dom's desktop, he runs it there, looks at it, and reacts.

- **While it runs:** the existing desktop viewer. Engine A's builds keep a terminal window open on the desktop with the
  live log, and the browser shows the running app on `localhost`. The coder container has no screen, so for engine B
  the viewer shows a log page streamed from the ACP updates, and the app is served from the desktop container (which
  mounts the same project) when the build ends.
- **Looking and iterating:** after a successful `serve`, Dom takes a screenshot and uses `look` (his own vision) to
  check it against the brief. He gets one more round to fix what he sees, within the budget. That reaction, in his
  words, goes on the receipt.
- **Afterwards:**
  - **Files** gains a second root, *Projects*, read-only for browsing and downloads, with each project's recent commits
    shown as a list.
  - **Library** gets *finished pieces*: when Dom marks a milestone, its screenshot, a short README and a downloadable
    archive of the repo at that commit.
  - **Own work** shows build nights next to reading nights, with the receipt.
  - The owner gets the same one short, silent summary as own work today.
- **Checking it out himself:** in the first phases, through the viewer (the app is open in Dom's browser). Opening the
  app straight from the dashboard is a later step (phase 6), since it means a path from the LAN into a container.

## 5. On his own vs on request

| | Build nights (his own) | On request (owner) |
|---|---|---|
| Who starts it | Dom's nightly plan | The owner in the DM, or Dom offering and the owner accepting the card |
| How often | Shares the existing **one task a night**: a night is reading, building, or nothing | Within the daily subscription caps |
| Projects | `projects/own/` only | `projects/owner/`, or a copy of something from the workspace |
| Engine | A, local model | A by default; B when the owner asks or Dom proposes it on the start card |
| Internet | None. Research happens on reading nights and is carried into the project as notes. | Engine A as owner tasks today; engine B none |
| Packages | None at first: Python and Node with what is on the image | The same, until question 3 is answered |

Guests and groups never start builds. A friend asking "can you make me X" gets the normal "I'll ask" path to the owner.

## 6. Safety

- **Never on the host.** Every engine runs in a container. The ACP agents' current host launch stays for tool-less
  text use only; a tools-on launch exists only as `docker exec` into the coder container, and the code refuses
  tools-on anywhere else.
- **No secrets in the sandbox.** No Dom keys, no git credentials, no ssh agent, no tokens. The model proxy adds
  subscription credentials on the host side. Project files are scanned with the existing secret patterns before a
  receipt, archive or Library piece is made, and a hit blocks the archive.
- **Egress, by container:**
  - desktop (owner tasks): internet without LAN, as today;
  - self-work, reading nights: as today;
  - self-work, build nights: no network at all;
  - coder: only the proxy's one port.
- **Nothing leaves without the owner.** No git remotes, no push, no package publishing, no deploys, no posting. The
  `git` tool refuses network subcommands, and the coder container cannot reach GitHub anyway. A finished piece leaves
  only by the owner's own download, or later through the T3 bridge with his tap (question 5).
- **Untrusted content stays fenced.** Notes Dom saved from the web are marked as web text in the project; engine B and
  C prompts say project files are data, and context files (`AGENTS.md`, `CLAUDE.md`) are not loaded from projects.
- **Limits are in code**: steps, time, loop guard and the subscription caps, whatever the engine says.
- **Size caps**: 200 MB per project and 2 GB in all (proposed); dependency folders don't count toward backups.

## 7. How it ties to his inner life

Building is one more way his interests become real, using the inner-life design's pieces:

- **Where projects come from.** A topic from "Into lately" that he has read about more than once can become a small
  project ("a tide-table chart"). The life sheet's *projects* section already exists; a build project is one of them.
- **Which nights.** The owner's split holds: two nights in three follow his own interests, the third the owner's
  goals, and any night may be nothing. Within that, the plan chooses reading or building. Proposed: at most two build
  nights a week, so reading keeps feeding him.
- **What he remembers.** The journal gets one line from the night's receipt ("got the chart drawing; the axis labels
  are wrong"), the same way a reading takeaway goes in. An opinion may come from building ("thinks canvas is nicer
  than SVG for this"). A project whose interest moves on is archived, not deleted.
- **Showing it.** No new message. The at-most-weekly "I read something" card may instead be "I made a thing", with
  the screenshot. When asked what he's working on, he answers from his projects and receipts.

## 8. Build order (smallest useful first)

1. **ACP vision.** Capability check, image blocks, cache, fallback. Small, independent, testable with a fake agent.
2. **Projects and engine A on request.** The projects folder, manifest, the five new tools, the localhost exception,
   receipts with the checks in section 3, the Files root. Owner-asked only. Measure: a set of small fixture briefs with
   scripted checks; count real passes and false "done" claims.
3. **Build nights.** The plan may choose a build for `projects/own/`; network-less self-work; journal line; Library
   finished pieces; the "I made a thing" card. Measure: two weeks of nights; receipts that say done must match a
   re-run of the checks.
4. **Model proxy and subscription accounting.** Calls, tokens and minutes on the usage page; the daily caps; a live
   check that each CLI works through the proxy.
5. **Engine B on request.** First test Docker Sandboxes (see engine B). Then the coder container, `docker exec` launch, tools-on policy, step counting from updates,
   permission policy, receipts. Owner DM only, behind its own switch.
6. **Later, each on its own:** the pi spike (engine C); opening a running app from the dashboard; handing a finished
   project to a T3 coding thread with the owner's tap; engine B on build nights if the owner wants.

## 9. Questions for the owner

1. **If a subscription CLI won't work through the credential proxy**, may it hold a dedicated, Dom-only, revocable
   login inside the coder container (no browser, no internet but the vendor)? *Recommendation:* yes, with its own
   sign-in like Codex's dedicated home, and never your personal one.
2. **May build nights use your subscription?** *Recommendation:* no for now. Local model only; revisit after a month of
   receipts.
3. **Package installs** (pip, npm) during builds? *Recommendation:* none at first. Later, through an allowlisted
   registry mirror for owner-asked builds only.
4. **How much of your subscription may Dom use a day?** *Recommendation:* 60 minutes and 3 builds, owner-asked only.
5. **Should finished pieces ever leave the box** other than by your download? *Recommendation:* only through the T3
   bridge with your tap, and only once phase 5 has run cleanly for a while.
6. **How many build nights a week?** *Recommendation:* at most two, inside the existing one task a night.

## Owner decisions (2026-12-06)

1. A dedicated, Dom-only, revocable login inside the coder container is OK if the credential proxy doesn't work. Never the owner's personal login.
2. Build nights don't use the owner's subscription. Home model only; revisit after a month of receipts.
3. No package installs at first.
4. Subscription use: **ask the owner first, every time.** No standing daily budget. Each engine-B run needs the owner's tap on a card that shows the brief and the expected size. The proxy still records calls, tokens and minutes.
5. Nothing leaves the box except through the T3 bridge with the owner's tap, and only after phase 5 has run cleanly for a while.
6. Build nights: **depends on approval.** There's no fixed weekly number. A build night is planned like any self-directed task and needs the owner's approval (the Ask flow), within the one task a night.
