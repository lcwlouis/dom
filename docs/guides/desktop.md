# Desktop network

Local mode uses an IPv4-only Docker bridge. Dom publishes the sandbox API on
loopback and mounts the browser profile outside the instance home. The profile
keeps browser logins between sessions.

Choose a subnet that does not overlap your LAN or other Docker networks. The
default bridge is `dom-desktop` with subnet `172.30.0.0/24`. Configure both under
`[desktop]` in `config.toml`.

On the Linux Docker host, use Docker's iptables firewall backend. Run the setup
with permission to manage Docker and the host firewall. Preview with
`dom desktop-setup <home>`, then pass `--yes` to apply the changes. The command
prints each rule it inserts and can be rerun.

```sh
sudo /path/to/dom desktop-setup /path/to/dom-home --yes
dom desktop-check <home> <lan-ip> --lan-port N --public-address 1.1.1.1
```

Replace `<home>` with your instance home and `<lan-ip>` and `N` with the IPv4
address and port of a LAN service known to answer from the host.
`desktop-check` runs Dom’s startup probe once against that service. The LAN
connection must time out, and the public control address must connect.
The `--public-address` flag overrides the IPv4 address in `probe_control` and
uses port `443`. The probe image (`probe_image`, default `alpine:3.22`) and
the AIO Sandbox image must already be on the host.

Setup builds a dedicated chain, `DOM-DESKTOP`, that holds every rule. `DOCKER-USER`
and `INPUT` each get one jump to it for the desktop subnet. The chain returns
established and same-bridge traffic to Docker's normal forwarding, accepts
established replies to the host, drops new connections to the host itself (host
input does not pass through `DOCKER-USER`) and drops new connections to private,
carrier-grade NAT and link-local ranges. Setup checks that the jump is rule 1 of
both parent chains and moves it back to rule 1 if another tool displaced it, so a
rerun after Docker restarts is always safe. Rules from an older Dom that sit
directly in `DOCKER-USER` or `INPUT` are redundant and can be deleted.

Setup also makes a second bridge, for [network plugins](../plugins/reference.md#limits-shared-by-every-surface),
which run in containers on every host (and, on a host without Bubblewrap such as a Mac, every plugin does): `dom-plugins`, subnet `172.30.1.0/24` (`[desktop] plugin_network` and `plugin_subnet`), created
with `com.docker.network.bridge.enable_icc=false` so containers on it cannot reach each other. Its own chain,
`DOM-PLUGINS`, holds the same rules for its subnet, so a network plugin reaches the internet but not your LAN, this
host, a desktop container or another plugin. Both jumps sit at the top of `DOCKER-USER` and `INPUT`, the desktop's
first. The two subnets must not overlap. On a Pi set up by an older Dom, run `sudo dom desktop-setup <home> --yes` again to add
the plugin bridge; until then network plugins are off and offline plugins run as before.

### Network plugins on the Pi

On a host with Bubblewrap (the Pi), network plugins stay off until all four of these hold. `dom doctor <home>` names
the first one missing on its `network plugins` line.

1. The pinned plugin image is pulled on purpose. Dom never pulls it on the Pi, where a pull once crashed it; until
   it is there, `dom doctor` says `plugin image not present: run docker pull <image>`. Run it when the Pi is
   otherwise idle. A running Dom notices it within five minutes; `dom doctor` sees it at once:

   ```sh
   docker pull python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
   ```

2. `sudo dom desktop-setup <home> --yes` has made the `dom-plugins` bridge and its `DOM-PLUGINS` chain.
3. `[desktop] lan_probes` lists at least one LAN service that answers a TCP connect from the Pi itself, such as
   your router's admin port: `lan_probes = ["192.0.2.1:443"]`. A device that is switched off proves nothing.
4. The rules survive a reboot: iptables rules do not persist on their own, so install the
   [`dom-desktop-network.service`](#reapply-at-boot) unit. Without it, network plugins go off after a
   reboot until setup runs again (Dom never trusts the rules: it proves them first).

Before network calls Dom proves the cut from inside a container on the plugin bridge: the public test address connects,
while every `lan_probes` service, this host and the bridge's gateway on Dom's ports, a sample of private addresses and
the cloud metadata service's well-known link-local address do not answer, the container has no IPv6 address or route (IPv6 is
switched off in every plugin container), and a public name resolves. A proof holds for a minute, and only for the bridge it ran on.

Network plugins look names up through public DNS servers, `[desktop] plugin_dns` (default `["1.1.1.1", "9.9.9.9"]`,
up to three public IPv4 addresses). Docker asks a container's DNS servers from inside the container, so the
resolver in this host's `/etc/resolv.conf`, usually your router or Tailscale's `100.100.100.100`, is cut off with the
rest of the LAN. If your network blocks outside DNS, set `plugin_dns` to a public resolver it allows; until a public
name resolves, `dom doctor` says network plugins are off.

## Docker Desktop on a Mac

Docker Desktop runs containers in a Linux VM, and the firewall has to live in that VM: the Mac has no iptables, and
the VM starts afresh with Docker Desktop. On a Mac, `dom desktop-setup <home> --yes` creates both bridges and writes
the rules to `<home>/desktop-firewall.sh` instead of applying them. Like setup on Linux, the script only inserts
missing rules at their place and never flushes a chain, so it is safe to run again. Apply it in the VM from a
small privileged container on the VM's own network, which Docker starts again whenever Docker Desktop starts:

```sh
dom desktop-setup /path/to/dom-home --yes
mkdir -p ~/dom-firewall && cp /path/to/dom-home/desktop-firewall.sh ~/dom-firewall/rules.sh
printf 'FROM alpine:3.22\nRUN apk add --no-cache iptables\nCOPY rules.sh /rules.sh\nCMD ["sh", "-c", "sh /rules.sh && exec sleep infinity"]\n' > ~/dom-firewall/Dockerfile
docker build -t dom-firewall ~/dom-firewall
docker run -d --name dom-firewall --restart=always --privileged --net=host dom-firewall
```

After a Dom upgrade that changes the rules, run `desktop-setup` again, rebuild the image and replace the container
(`docker rm -f dom-firewall`, then the last two commands). Dom never trusts the script ran: the desktop proves the
cut before every start, and network plugins before calls, reusing a proof for a minute on the same bridge (so a call
may end up to a minute plus its own timeout after the last proof). Until the
rules are in place, local desktop tasks and network plugins are off. On a Mac without Bubblewrap, plugins run in
containers: offline plugins need only Docker, but with no Docker at all, no plugin runs, offline ones included.

## Chromium and startup

In **Today → Tasks**, choose **Start computer** to get the local desktop ready ahead of time.
For a direct request such as “Open example.org”, Dom can also prepare the default local
computer while the owner reviews a start card. The browser starts with its usual profile,
mounts and firewall checks. Dom waits for approval before starting the task.
Declining the card stops an unused computer. The idle check also stops it when
the usual timeout or the card's two-hour lifetime runs out, whichever comes first.
Opening the viewer or starting another task switches it to the usual idle timeout.
Remote, guest and named computers and project builds skip this preparation.

To measure the cost of starting the services on a development host, run
`python -m scripts.desktop_startup_eval` with the sandbox image already installed.
The script creates disposable containers with networking disabled and a fresh profile.
It compares the desktop API and browser with the same browser running alone. The latter
has no task API or viewer. Neither measurement includes the host's firewall probes,
workspace checks, access checks or first model call.

Local mode passes the packaged `seccomp-chromium.json` profile to Docker.
Docker’s default profile blocks namespace operations Chromium needs to start
its sandbox. The packaged profile permits `unshare`, `setns`, `clone3` and
the user, PID and network namespace flags on `clone`. It keeps the default
deny action, and Dom keeps Docker’s `no-new-privileges`, process and memory
limits. [Profile provenance and rule changes](../../dom/desktop/README.md)

A local container starts with `--cap-drop ALL` and gets back only `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`,
`SETGID`, `KILL` and `SYS_CHROOT`. The image's entrypoint runs as root to add its user, change file owners and start
its services under that user; Chromium's own sandbox needs `SYS_CHROOT`. Without it the browser never answers on its
debugging port. The container does not run as a non-root `--user` or with a read-only root filesystem, because the
AIO Sandbox image does not start that way. As another user, the entrypoint stops on `mkdir: cannot create directory
'/var/run/gem': Permission denied`. Read-only, it exits with code 10 on `groupadd: cannot lock /etc/group`.

Dom disables Jupyter for local containers. `run_python` writes a temporary
script and runs it with `python3` through the Bash API. Each call runs in a
fresh interpreter and returns stdout, stderr and the exit code.

Dom waits up to `[desktop] start_timeout_seconds` (default `180`) after the
container starts for the API to respond and then for Chromium’s tab list to
be available. A timeout reports `API not healthy` or `browser did not start`.

While a local container starts, the Tasks page shows the stage it is on and the seconds since the start was asked for;
it estimates nothing. When the start ends, one log line gives the time each stage took:
`desktop cold start (default) ready after 88.2s: queue 0.0s, image 0.3s, …`. A failed or cancelled start names the stage
it ended in. The line holds stage names and times only, never an address, a key or a container name you chose. A reused
container, a refused start and a remote host log nothing.

Chromium needs a newer font index than the image ships, and without one it reads every font in the image (870 MB) at
each start. After a desktop stops, Dom makes that index once for each image, in a throwaway container with no network
and no mounts, and keeps it in `desktop-fonts` in its home (4 MB). Every later start mounts it read-only. On a Raspberry
Pi 4 with a memory card, the 2026-12-25 test measured 38–41 seconds with the index and 50–54 seconds without, for the
container, its services and the browser. You can delete the folder at any time; Dom makes it again.

On a Raspberry Pi running Debian 13 (aarch64) with Docker’s iptables backend
and `ghcr.io/agent-infra/sandbox:latest`, the 2026-11-19 bring-up measured
about 22–67 seconds for the API with Jupyter disabled and about 4–5 minutes per
start with Jupyter enabled. An unconfined diagnostic run reached browser
readiness in about 59 seconds and measured about 8 seconds for a page load and
1.7 seconds for a screenshot. These timings vary by host and workload.

## API key gateway

Each local container gets a new random API key at start, and Dom passes it in an environment variable. The
image's nginx gateway checks the key, but as shipped it let two kinds of request through without it: a `Host`
header of the form `<port>-<anything>`, which it sent straight to that port inside the container (including its
own trusted API server), and a `GET` whose address ended in `.json`, `.js`, `.png` or a similar suffix, query
string included. Either one let any program on the Docker host, or another container on the desktop network, run
commands in the desktop, where the browser's logins live.

Dom mounts its own copies of the two nginx files, read-only, over the image's:
[`dom/desktop/gateway/`](../../dom/desktop/gateway/). With them, every request except `GET /v1/ping` needs the
key, and the `<port>-` host routing is gone. Dom never used it: the live viewer reaches the container's
`/websockify` with the key, and a build's app is opened by the browser inside the container on `localhost`.
This applies to every local container: the owner's, named ones, Dom's own work and guest containers. The
build-check containers run Dom's helper instead of the image's entrypoint and have no gateway.

After the API answers, and before anything uses the container, Dom sends three requests without the key: a plain
one, one with `Host: 8081-…` and one ending in `.json`. Each must be refused with a `4xx`. Anything else, including
a timeout, a redirect or a `5xx`, means Dom removes the container and reports that the API answered without the
key. If a newer image no longer accepts the two files and the container stops during startup, Dom reports that
instead. Either way the desktop does not start until the files match the image again.

A remote sandbox with an API key gets the same three requests each time Dom connects, and Dom refuses to use one
that answers any of them. Start the remote container with the same two mounts:

```sh
-v /path/to/dom/desktop/gateway/nginx-server-with-auth.conf:/opt/gem/nginx-server-with-auth.conf:ro
-v /path/to/dom/desktop/gateway/nginx-server-port-proxy.conf.template:/opt/gem/nginx-server-port-proxy.conf.template:ro
```

## Browser loopback guard

Inside the container, the image serves several things on loopback with no key: its trusted internal router on
`127.0.0.1:8081` and its API server on `:8091` (both run shell commands, and their CORS accepts any origin), a
websocket bridge on `:6080` to the VNC server on `:5900` (no password), and the browser's debugging port `:9222`. The
gateway above only guards the published port. A web page open in the desktop's own browser could call these
directly and get shell access, which undoes the rule that keeps Dom's self-directed tasks and guest tasks off shell
and Python (issue #237).

Dom adds two things to every local container:

- A Chromium managed policy, mounted read-only at `/etc/chromium/policies/managed/zz-dom-loopback-guard.json`
  ([`dom/desktop/browser-policy.json`](../../dom/desktop/browser-policy.json)). It blocks Local Network Access for
  every site, so a web page cannot send a request to loopback or a private address, and Chromium does not ask
  first. It also blocks navigation to ports 5900, 6080, 8081, 8091 and 9222 on any host name or address
  (`localhost`, `[::1]`, `0.0.0.0`, the container's IP, a DNS name that resolves to loopback), because Local
  Network Access does not cover top-level navigation. It blocks `file://` pages too: Chromium counts them as local,
  so Local Network Access would let them reach the keyless ports, and Dom never opens one. It empties the allow lists, and its name sorts after the
  image's own policy files, so where they set the same policy, Dom's wins.
- Two Chromium switches, passed in `BROWSER_EXTRA_ARGS`. `--enable-features=LocalNetworkAccessChecksWebSockets`
  puts websockets under the same check (Chromium 146 leaves them out, so any site could open the VNC bridge).
  `--ip-address-space-overrides=127.0.0.1:8080=public` makes the API's own port count as a public site, so Dom
  can test the guard without the internet. That port wants the key for everything except `GET /v1/ping`.

After the browser answers, and before anything uses the container, Dom opens a tab on
`http://127.0.0.1:8080/v1/ping`, a page Chromium treats as a public site. From that page it tries
`fetch()` to 8081, 8091 and 9222 (as `127.0.0.1` and `localhost`) and a websocket to 6080. Then it tries to open
each of the five ports as a page. Every attempt must fail. A request still waiting after 5 seconds counts as
reached: without the policy, Chromium shows a permission prompt instead of refusing. Dom closes the tab
afterwards. A check that could not run (a slow tab, say) is tried once more. If anything got through, or the
check still could not run, Dom removes the container and names what the
page reached. Without the policy or without the switches, the check fails.

What the guard does not cover: a page served from inside the container itself, such as a build's app on
`localhost:3000`, is on loopback too, so Local Network Access does not apply to it. Dom's own browse tool opens
only public host names on ports 80 and 443, nothing in the container listens on those ports, and pages cannot
navigate to the keyless ports. Build containers already give their tasks a shell.

A remote sandbox should get the same policy file and switches:

```sh
-v /path/to/dom/desktop/browser-policy.json:/etc/chromium/policies/managed/zz-dom-loopback-guard.json:ro
-e "BROWSER_EXTRA_ARGS=--enable-features=LocalNetworkAccessChecksWebSockets --ip-address-space-overrides=127.0.0.1:8080=public"
```

Dom does not run the browser check on a remote sandbox. The check opens a tab and switches to it, and a remote
sandbox's browser may already be in use by a task when Dom connects.

## Reapply at boot

On a systemd host, put a unit like this in
`/etc/systemd/system/dom-desktop-network.service`. Set the paths to the installed
Dom executable and instance home.

```ini
[Unit]
Description=Dom desktop network
Requires=docker.service
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
ExecStart=/path/to/dom desktop-setup /path/to/dom-home --yes
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
```

Enable it with `sudo systemctl enable --now dom-desktop-network.service`.

## Startup firewall check

Dom proves isolation before **every** container start. Nothing is cached: a pass
for one start says nothing about the next. First it runs `docker network inspect`
and refuses to start unless the network is an IPv4-only bridge whose subnet equals
`[desktop] subnet`. Then it runs a throwaway `probe_image` container
(`--pull=never --rm`) on that network. The container uses busybox
`nc -z -w 3` against each target on its own:

- every `[desktop] lan_probes` entry,
- the network's gateway on the dashboard port (`[web] port`) and on port 22.

A target passes only if its single connect **times out**. A connect that succeeds
or is refused means the target is reachable, and Dom refuses to start, sets the
status to `error: LAN reachable from the sandbox — run dom desktop-setup` and sends
the owner one DM.

The probe also connects to `probe_control`, a public address that must answer. If
it does not, the probe container had no working networking and its timeouts prove
nothing, so the result is "could not verify" and Dom refuses to start (fail
closed).

`probe_control` is an IPv4 literal with a port. Each `lan_probes` entry is an IPv4
literal or an mDNS `<name>.local` host name with a port, for example
`lan_probes = ["192.0.2.1:443"]`; other DNS names are rejected when the config loads.
The probe container cannot resolve mDNS, so Dom resolves each `.local` name on the
Docker host before every probe and checks every IPv4 address it returns. A name that
does not resolve fails closed. The firewall rules block the private ranges whatever
the names resolve to. In local mode an empty `lan_probes` also refuses to start.

## Remote mode

Dom cannot inspect a remote host's firewall. Remote mode therefore refuses to
start the desktop unless you set `[desktop] remote_isolation_confirmed = true`,
which asserts that you checked the remote host cannot reach your LAN or the Dom
host.

Run the firewall unit on the Docker host before requesting a desktop task.
The firewall unit runs in the system manager, while `dom install-service` uses
the user manager. In local mode Dom checks the rules before each container start.
The firewall commands use `iptables -w`.

## Asking after outside content

In a reply that has read outside content (web, mail, files, other people's messages, a message you forwarded or a photo
or document you sent, or a task report still in the chat window Dom reads), `start_desktop_task` does not start the task. Its exact brief and container wait on an
Approve/Reject card, like a message to another chat (see
[Outside content](../concepts/privacy.md#outside-content)). Approving while the desktop is busy leaves the card pending.

## Reading Dom's own code

The desktop worker knows the public repository URL (`[update] repo_url`, shown by
`self_inspect`) and may `git clone` it inside the sandbox to read code and history. It is
read-only: the worker never pushes, never commits to it and uses no credentials. The clone
needs the sandbox image to include `git`.

## Several containers

Dom can run more than one desktop container, for example one per project, so a
login or a long task in one does not block the others. `start_desktop_task` takes an
optional container name (lowercase letters, digits and hyphens, up to 24). Without
one the task runs on `default`, the container that existed before. Each container has
its own task slot, Docker name (`dom-desktop` for `default`, `dom-desktop-<name>`
otherwise), loopback port (the next free one from `[desktop] port`), browser profile
(`desktop-profile`, then `desktop-profile-<name>`, so logins last per container) and
idle timer. A named container is created on first use and forgotten once it is stopped
with no task; its profile stays on disk.

Hosts are the machines that run containers. With no `[[desktop.hosts]]` table, the
`[desktop] mode` settings are one host named `default`, so existing configs work
unchanged. To set limits or add machines, list hosts:

```toml
[desktop]
lan_probes = ["192.0.2.1:443"]

[[desktop.hosts]]
name = "pi"
mode = "local"          # Docker on this machine; at most one local host
max_containers = 1      # the Pi's default
min_free_memory_mb = 512  # kept free besides the container's own 1600 MB limit

[[desktop.hosts]]
name = "studio"
mode = "remote"         # one sandbox API Dom connects to; the container is named "studio"
url = "https://studio.example.org"
remote_isolation_confirmed = true
min_free_memory_mb = 16384
```

A remote host is one container because Dom cannot start containers there; add a host
entry per sandbox. The first listed host runs `default`.

**Resource checks.** Starts on a host are serialized. Before starting a container Dom
checks, and refuses with a message that says why instead of starting:

- the host already holds `max_containers` containers. A computer reserves its slot
  during approval processing, while queued or running and until Docker confirms
  removal. The refusal names the computers holding slots.
- free memory is below the container's 1600 MB limit plus `min_free_memory_mb`. A local
  host reads `MemAvailable` from `/proc/meminfo`. A remote host reads it through the
  sandbox's shell (`/proc/meminfo` inside the sandbox), which shows the machine's memory
  on Linux hosts but the Docker VM's on Docker Desktop. If the figure cannot be read and
  a floor is set, Dom refuses. A remote floor of `0` (the default) is not checked.

A refusal is not a failure: the container stays stopped, the task is not queued and the
reason goes back to the model and the dashboard. Idle containers stop on their own
`[desktop] idle_minutes` timer, which frees their slot.

**Isolation.** Every local container joins the same `[desktop] network` bridge, so the
firewall rules above cover all of them, and Dom runs the LAN probe before **every**
container start, not once. Containers on that bridge can reach each other (not your
LAN); each has its own random API key.

**Dashboard.** The Tasks page (Work, then Tasks) lists every container with its host, state and
task, and each host's container limit, above one newest-first list of desktop tasks and Dom's own
work. Open a task for its steps, its result (marked as unchecked web text), files and screenshots, and to
cancel or delete it. `/app/work?task=<id>` opens one desktop task and `/app/work?own=<id>` one of
Dom's own (the id is the task's public id; a link from before v0.9.2 names it by its number and still opens it). `/app/work?container=<name>` shows one container; the live viewer
and the Open Desktop button in a handoff message carry the name. Handoff and report messages, `/tasks` and `/status` name
a non-default container, and screenshot files are prefixed with it.

**Cancelling in chat.** Dom cancels a task only when your new message asks for it and names one task: "cancel the
parcel task", "stop the task" when you have only one, `cancel #<id>`, or "cancel it" as a reply to that task's card.
Code checks your words, so his own status lookup never counts as a request. If your message could mean a cancel but
doesn't settle which task (a question, a quote, two tasks that fit, a voice note, or a language other than English), he
cancels nothing and sends a card with a Cancel button for each active task.

## Documents

Send a document to the owner DM with the caption `/desktop` (or `/desktop@<botname>`)
followed by a space or nothing. Other captions, such as `/desktopx`, are ordinary
chat. Staged documents are bound to the next desktop task when it is queued and
uploaded to a fresh `/home/gem/inbox-<task id>/` in the sandbox (the task's public id, e.g. `d3f9a0c71b2e4d58`). If the upload
fails, those documents are dropped and the task report says so. After the task Dom
removes that directory and logs a warning if the removal does not exit with 0.

## The shared workspace

`<home>/workspace` (created owner-only) is one folder that Dom's `files` tool, the owner's desktop and the
dashboard's Files page (Library → Files) all use. A local desktop container mounts it read-write at `/workspace`, so
a file Dom writes is a file the desktop sees, and a file the desktop saves there (a download, a result) is one Dom can
read. The default container and every other local one get the mount; Dom's own self-directed `self-work`
container and a remote desktop host never do. The browser profile stays outside the home, as before.

- **What lands there.** A document sent in the owner DM, with any caption, is saved to `workspace/inbox/` under a plain
  name (a second `report.pdf` becomes `report-2.pdf`), at most 20 MB, downloaded in the background while Dom's reply
  waits for it like any other media. Dom is told the file's name, type and path in the message's `<media>` tag, and
  reads it with `files`. A `/desktop` document is staged for the task as before and also saved there, from the same
  download. A file sent from the dashboard's Talk page (its paperclip button) lands the same way, with the same 20 MB
  limit, from the bytes the page sent: it goes to Telegram as a document with the 🖥 mirror caption and is saved
  before the message is recorded, so Dom's turn already sees where it is. The desktop's own task prompt says
  `/workspace` is shared.
- **File tools.** In the owner DM only, `files` has `list`, `read`, `write`, `fill`, `combine`, `send`, `move` and
  `delete`. `read` returns text, Markdown, CSV, JSON and similar text files, PDF text and form fields (with
  [`pypdf`](https://pypi.org/project/pypdf/)), Excel sheets (`.xlsx`), Word documents (`.docx`) and PowerPoint slides
  with their speaker notes (`.pptx`), twelve thousand characters at a time with the offset of the next part. What it
  returns is fenced as untrusted data.
  Writes are at most a million characters, a workspace holds at most 500 MB, and `private/`, `.env`, `state.db` and the
  rest of the home are not under the folder, so they cannot be named.
- **Changing a file you name.** When your message asks for a change to one named text file and Dom has read all of it for that
  message, he can save the change by sending only the new text. Code sets the path and the version he read, and refuses
  the save if the file was changed, replaced, linked or removed since. A name that several files have, a second file
  name in the message, or a name found only in a file's text selects nothing. For example, “Update notes.md using
  report.pdf” won't replace either file. Ask Dom to read the report first, then send “Update notes.md with that
  summary” as a separate message. When a file is selected, the same
  check applies even if the model repeats the path. To make a separate copy, name both the source and a new
  destination, including its folder. Dom leaves an existing destination alone, even if someone created it
  while he was preparing the copy.
- **Excel forms.** Dom can fill in a copy of an Excel form, such as last month's timesheet, and save it under a new
  name. The layout, pictures, drop-downs and totals stay, and your original is never replaced. He then reads the saved
  file back. Code points out a total that leaves out a neighbouring cell, and a date still in another month. He can only
  write values and plain totals, and only choices a drop-down allows. A workbook with macros, form controls, shapes or a
  signature is refused, since saving it would lose them. Some previews on a phone show totals only once the file has
  been opened in a spreadsheet app. Workbooks go up to 5 MB and are read in a separate process, like PDFs, with
  [`openpyxl`](https://pypi.org/project/openpyxl/).
- **Word documents.** Dom reads a `.docx` as numbered paragraphs (`P3`) and table cells (`T1.B2`), and fills one in by
  those addresses: the paragraph keeps its style, and new words look like the ones they replace. Your original is never replaced. A
  document with macros, a signature or tracked changes is refused, and so is a place that holds a field Word works out
  itself, a drop-down, a date picker or a tick box of Word's own. Headers, footers and text boxes are read but not
  filled.
- **PDF forms.** Dom can fill in the text boxes, tick boxes, radio buttons and lists of a PDF form and save a copy. A
  signed or password-protected PDF is refused. A PDF without form fields can't be edited; ask for a new document.
- **New documents.** Ask for a Word document, a PDF or a spreadsheet and Dom writes one. A letter, minutes or anything
  else you will pass on comes as a file, says only what you told him, and has [brackets] where something is missing. A
  workbook may hold only simple formulas (totals, averages, counts, `IF`, `ROUND` and arithmetic), none that reach
  outside the file.
- **PDFs from other files.** Dom can turn a Word, Excel or PowerPoint file into a PDF, and put pages of several files
  into one. Your originals stay as they are. Making a PDF from words or an Office file needs Docker on the computer that
  runs Dom, and happens in the same shut-in container that draws
  [page pictures](../concepts/privacy.md); joining and splitting PDFs does not. Until that container's one-time setup is done
  (about ten minutes, about 1 GB of disk), Dom says so and offers the Word or Excel file.
- **Getting a file.** Ask Dom to send you a file and it arrives in your DM, with a button to the Files page when your
  dashboard has a public address.
- **Your own files.** Groups and friends can read `shared/` when that setting is on, so Dom saves your files elsewhere
  unless you ask him to share one.
- **Links and tricks.** The desktop runs untrusted web content and can leave anything in `/workspace`, so every path
  is walked one directory at a time without following links (`O_NOFOLLOW` against the directory just opened), and only
  regular files and directories are touched. `..`, absolute and hidden paths are refused; links, pipes and devices are
  neither listed nor opened. A file with more than one name (a hard link the desktop made, say from the owner's folder
  into `shared/`) is never read, served or archived in any scope: Dom says "this file has several links; copy it to read
  it".
- **Reading safely.** PDFs, Excel, Word and PowerPoint files are read and written in a separate process with a memory
  and CPU limit, a 30-second wall-clock limit and a cap on its output, killed when the limit passes or the request is
  cancelled. On Linux with [Bubblewrap](https://github.com/containers/bubblewrap) that process also has no network and
  sees only Python and its libraries, never your files or keys; elsewhere it is a plain process. `dom doctor` says
  which. Size limits: a PDF 10 MB, a Word document 10 MB, a presentation 20 MB, a workbook 5 MB.
- **What the desktop can read.** The whole workspace it mounts, `inbox/` and `shared/` included, whatever the
  chat-sharing setting says: that setting limits what groups and friends reach through Dom, not what the owner's desktop
  sees. Nothing outside the folder is mounted.
- **The size cap.** The 500 MB cap is a soft one. A bind mount has no quota, so the desktop could fill the disk behind the
  file tools, and one download or write can overshoot the cap before the next check notices. Dom measures the workspace (a
  bounded walk, reused for a few seconds) after every desktop tool step, and measures it fresh, never from that reuse, when a
  task ends, before a new task starts and when the Files page reports its size. Over 500 MB,
  the running task stops with a clear result, no new desktop work starts, the `files` tool and the Files page refuse writes
  (deleting still works), and the owner gets one quiet notice with a link to Files, again only after the folder has been
  under the cap. `dom doctor` reports the size against the cap.
- **Sharing with chats.** `[workspace] share_with_chats` (off by default; Settings → What Dom may do) lets groups and
  friends' DMs list and read `workspace/shared/`, and nothing else, never write. A document sent in such a chat
  then lands in `workspace/shared/inbox/<chat id>/`, readable only by that chat (and the owner). Off, documents in
  groups and friends' DMs are not downloaded.
- **Leaving the sandbox.** Sending a file from the workspace to a website still asks the `upload` permission
  (the desktop may now upload from `/workspace`), and anything the desktop sends to Telegram still asks `download`.
  The dashboard's own download and upload are behind its login.
- **Backups.** `dom backup` includes the workspace. It walks it by directory descriptors without following links, opens
  each file the same way and archives only regular files with one name, from the open descriptor, so a file swapped for
  a link mid-backup is not followed. Links, pipes and multi-name files are skipped and counted in the log, and no more
  than the 500 MB cap is archived. When the files do not all fit, the newest (by modification time) are kept and the log
  names what was skipped; a file over 20 MB is skipped too. Only a regular file named exactly like the half-written files
  the workspace stages (`.incoming-` and twelve hex digits) is left out; any other `.incoming-...` file or folder is
  yours and is archived.
- **The container's user.** A bind mount shows the host's file owner, so the desktop's own user must be the folder's
  owner. The image starts as root but runs the browser and its file tools as its `gem` user (uid 1000 by default), so
  that is the user Dom checks: at each start a throwaway container reads `gem`'s uid and, as `gem`, writes and deletes a
  file in `/workspace`. If that uid differs from the folder's owner, or the write fails, the desktop starts **without** the
  workspace and still works; the reason is logged, shown by `dom doctor` and on the Files page ("the desktop can't write
  to the workspace: its user is uid X, the folder belongs to uid Y"). A Linux host with Dom at user 1000 matches. Where it
  does not (Dom at another user, or Docker Desktop on a Mac), change the owner of `<home>/workspace` to the desktop's uid;
  the folder stays mode 0700.
- **A slow document.** A turn with a document in it waits up to the 60-second download limit for the file to land. If it
  has not, Dom is told "the file is still arriving"; when it lands Dom gets an event, and the message gets a normal turn
  once, after any turn still running has replied: the original request and the history before it, a note saying where the
  file is, and Dom's file tools for that chat's scope (the same topic, never wider than the chat). It does not run if a turn
  that ran meanwhile already found the file saved, or if Dom has gone offline (the event waits in the chat for Dom's next turn).

## Builds on Dom's projects

When the owner asks Dom to make or fix something, it can do the work as a **build**: a desktop task on one project,
with its own tools and a receipt that Dom's code writes from checks it ran itself. Builds are for the owner only. They
start only from the owner's DM, run only in a local container and never in Dom's own `self-work` container. Turn them
off with `[desktop.builds] enabled = false`.

**Changing a running build.** For progress, ask “How is the build going?” Send a change separately, with the task
ID from **Tasks** and the exact instruction, such as “Put unread books first.” When Dom recognises a status
question and an edit together, he can report progress and ask you to separate the edit. Check **Tasks → Inspect**
to see whether a change was queued or added to the brief. A change to the brief still needs to pass the build checks.

**Projects.** `<home>/projects/` has `owner/` (things the owner asked for) and `own/` (kept for Dom's own projects,
which this release does not build). Each project is a folder and a git repository, with a `dom-project.toml`:

```toml
name = "tide-chart"
why = "A chart of this week's tides for the harbour"
test = "python3 -m unittest"
run = "python3 app.py"
port = 4321
```

`name` is lowercase letters, digits and hyphens, up to 40. `why` is one line. `test` and `run` are shell commands
run in the project folder, and `port` (3000–5899, except 4096, which the image uses) is where `run` must answer.

**Which container sees what.** A local owner container mounts its own staging folder,
`<home>/projects/.building/<container>/`, at `/projects`, and only when the workspace mount works for it too (same
user check). The folder is empty except during a build: Dom moves the one project being built into it when the build
starts and back when it ends, however it ends. Before moving it back, Dom removes the container, with everything the
build left running in it; the browser profile and the workspace are folders on this computer, so they stay, and the
next task starts a fresh container. A build can write to both (its browser's cookies and storage, files in the
workspace), and what it writes there carries into every later container, so removal clears the container, not those. If the container can't be removed, Dom kills every process in it that still
touches `/projects` (its working folder, an open or mapped file) before moving the project, from this computer with
`docker exec` and the image's own `/usr/bin/python3 -I`, not through the container's shell. That is housekeeping,
not a boundary: the checks never rely on it. At startup and before every owner task, Dom clears the folder. Only the project the container's latest
build named goes back to `owner/`; anything else found there goes to `projects/.quarantine/` and is logged, never into
`owner/`. A plain owner task sees an empty `/projects`. No other project, and nothing of `own/`, is ever in a
container. Guest and `self-work` containers get no `/projects` at all. While a project is in a build it is missing from
the Files page, and one build per project runs at a time.

**Asking for one.** `start_desktop_task` takes `project` (the name), and for a new project `why`, `test_command`,
`run_command` and `port`, plus `checks`: `build_test` (the default), `build_run` or `build_test_run`. A new project is
made only when the task starts, never earlier. A build whose checks need a command the project doesn't have is refused
before it starts. After outside content, the build waits on the usual Approve/Reject card, which shows the project, its
checks and the test and run commands it will use.

**Plugin builds.** A build may make a plugin: `start_desktop_task` with `plugin` (the plugin's name) and, the first
time, `why`. Its project is `projects/owner/plugin-<name>` (with `_` as `-`), and its `dom-project.toml` has one more
key, `plugin`. Its commands are fixed by Dom, so the owner never states them: the tests are
`python3 -m unittest discover -s tests`, and nothing runs on a port. The layout is `plugin/plugin.toml` and
`plugin/main.py` (plus at most 8 more `.py` files: exactly what ships, under the usual plugin rules) and
`tests/test_*.py`, which are never shipped. The tests get Dom's `_dom` and a small `domtest` on their path, outside
the project: `domtest.call(kind, name, args)` runs `plugin/main.py` with one request line, the way the plugin sandbox
does, so tests use the real protocol and never import `main.py`. The checks are `build_plugin`: built, tests, and a
`plugin` check that runs after the tests on the commit's files. It reads `plugin/` out of the commit, validates it on
this computer with the plugin rules (only parsing), needs at least one `tests/test_*.py` and a `self_test`, and runs
the plugin's trial in the plugin sandbox: Bubblewrap, or the container runner where there is none. The trial is
offline, with empty, disposable storage. The receipt records the plugin's hash, what it offers (tools, commands,
panels, network, storage) and which runner ran the trial, in Dom's words only: what the plugin printed is never a
receipt line.

**From receipt to card.** Only a `done` plugin build makes a card. Dom's code takes the exact `plugin/` files from
the commit, stages them at `plugins/<name>/` as pending (the hash must be the one on the receipt), and files the plugin
card in Waiting for you, with the trial the check already ran. The receipt says which card waits. The review page shows
"Built in #… · tests pass · trial passed", the commit with a link to the project under Files, the receipt, and the
tests, collapsed and marked "not shipped". Approving still needs the owner's review of that exact hash, and if the
files on disk change first, the card says "Plugin changed". A `partial` or `blocked` build makes no card. In the
owner's DM, `draft_plugin(name, brief)` is how Dom asks for one: it starts such a build, or holds on the usual start
card after outside content. With builds off it says so and does nothing. Dom may say he made a plugin only when its
receipt says done, and that it is live only once the owner approved it.

**Network plugins.** A build has no internet, so a plugin that reads the web is tested offline. `draft_plugin` may
name up to 3 public `https://` `sample_urls`, and the start card shows them. Before the build's internet is cut, Dom's
own Python in the build's container fetches each one once, which cannot reach the LAN. It looks the name up itself and
connects only to an address that lookup found public, so a name that answers differently a second time is never
fetched from a private one. It is not the desktop's browser, so no login or cookie goes with it, and it follows no
redirect. The engine and this computer fetch nothing.
A URL is skipped when its name resolves to a private address, when your site rule for it is Ask or Never, or when it
holds a line of your private notes (two words are enough), even spelled into its query. Each response as it came, up to 256 KB, is saved to
`fixtures/sample-<n>.txt`, under a header line that marks it as web text. A URL that fails is noted on the receipt.
The tests call `domtest.call(..., web={url: "fixtures/sample-1.txt"})`, which serves those pages to
`urllib.request.urlopen` in the plugin through `unittest.mock`. The self-test must pass offline. The receipt says
`Network: not tried; offline tests only`. After review, **Try it live** on the review page runs the self-test, and
only the self-test, once with the network on, at most 3 times per version, and Approve waits for one that passes. A failing check offers
**Ask Dom to fix**, which starts an update build whose brief carries the failure as data.

**Plugin updates.** A change to a plugin is another build on its project ("make bus_times also show the last bus"):
a new commit, a new hash, a new receipt and a new card. The review page shows the diff against the approved version.
While the update waits, the approved version is off, and its card and review page say so. **Reject** brings the
approved version back: Dom writes its saved copy to `plugins/<name>/` only if those bytes hash to the approved hash,
and the plugin is approved again with its own trial. If the saved copy does not match, nothing comes back and the
owner's log says why. A plugin the owner had turned off is never brought back this way. If `plugins/<name>/` differs
from the project's `plugin/` (a hand edit, or a version the owner rejected), the next build's start card says so,
because the build starts from the project.

**The approved manifest.** Dom keeps the manifest each build used in its own database. The next build compares the
project's `dom-project.toml` with it. If the file changed in between (a build edited it, say), the build is refused
and the refusal names what changed. To build anyway, the owner states the commands again (`why`, `test_command`,
`run_command`, `port`): Dom writes them to the file and that build uses them. Stating them on any build updates the
manifest the same way. Changes to the project made before the build starts are committed as their own commit, so they
never count as the build's work.

**The tools.** Besides the usual desktop tools, a build gets:

- `edit_file`: an exact replacement. `old_text` must match exactly once, in a file of at most 1 MB.
- `search_files`: ripgrep over the project, capped at 100 lines. The results are fenced as untrusted data.
- `git`: only `status`, `diff`, `log`, `add`, `commit`, `checkout`, `branch` and `restore`. `remote`, `push`, `fetch`,
  `pull`, `clone`, `config`, `credential` and the rest are refused by name, as are options before the subcommand and
  options that run programs (`--exec`, `--upload-pack`, `--ext-diff` and the like). Every git call runs with hooks,
  credential helpers, fsmonitor, editors and every transport turned off (`protocol.allow=never`), and with every
  filter and diff driver the repo's own config defines overridden empty. This list shapes what the engine is offered;
  it is **not** a network boundary. The desktop's `run_shell` and `run_python` tools can run any git command; what
  keeps a build off the internet is the cut below.
- `run_tests`: the manifest's test command, in its own process group, killed after `[desktop.builds] test_seconds`
  (default 100). It returns the exit code and the last 3,000 characters of output. The test and run commands get a
  fresh, empty home (with its XDG folders) and no per-user config: no Python user site (`PYTHONNOUSERSITE`), npm's user
  and global config each at its own missing file (npm refuses one file named for both), no pip config and no global
  git config. This run is for the engine to see where it stands; the receipt never uses it.
- `serve` and `stop_server`: start the run command with `HOST=127.0.0.1` and `PORT` set and wait up to
  `serve_seconds` (default 30) for the port to answer. A redirect is the answer, never followed. A port that already
  answers is refused, and a server listening on anything but loopback (`127.0.0.1`, `::1` or `::ffff:127.0.0.1`) is
  stopped. The app's process id is kept by Dom, not in a file in the container. `stop_server` stops only a process that
  still leads its own group in the folder it was started in. Like `run_tests`, this is the engine's own view.

These tools run Dom's helper in the container as `/usr/bin/python3 -I`, with its code on stdin, so a `python3`
planted earlier on the container user's `PATH`, a user site or a script file swapped in /tmp is not what runs. The
shell that starts it is still the container user's own (the sandbox's shell reads `~/.bashrc`, and a function there
can stand in for any command), so nothing it answers counts for the receipt.

The tools add no package installs.

**No internet during a build.** For the length of a build, the desktop container has no internet: no route out, no
DNS, and no other container on the desktop network. It stays on that network, because Dom reaches the desktop's API
through the port Docker publishes for it, and a container taken off its network, or moved to an internal one, loses
that port. Instead (`dom/desktop/offline.py`):

- Before the build starts, a short-lived helper container joins the desktop container's network namespace and cuts
  it off. Every default route goes (IPv4 and IPv6). Docker's own DNS resolver, `127.0.0.11`, is routed to a blackhole,
  because that resolver forwards from the host and would answer without a route. Routes only steer sockets that ask
  the routing table, and a socket bound to a device (`SO_BINDTODEVICE`) skips them, so the packets themselves are
  dropped too, with `tc` on each interface's way out: on loopback, everything to the resolver; on every other
  interface, everything but ARP and plain IPv4 packets to the desktop network's gateway, which the published API's
  replies go to. Plain means a 20-byte header: a packet with IP options, a source route among them, is dropped. Other containers on the desktop network get no answer.
- The helper is the desktop container's own image, by the id Docker reports for that container, run with
  `--pull=never`, so its `ip` and `tc` are the image's, untouched by anything that ran in the desktop. It joins the
  container by id, so it can never act on a newer container of the same name. It runs as root with
  `--cap-drop ALL` plus `NET_ADMIN` only, `no-new-privileges` and a read-only root, checks that every route change
  and filter is in place before it exits, and is removed when done. The desktop container has no `NET_ADMIN`, so
  nothing in it, root included, can change a route or a filter.
- Dom then checks from inside the desktop container, with `docker exec` and `/usr/bin/python3 -I` rather than its
  shell: no route through a gateway (IPv4 or IPv6), a public name that does not resolve, and no answer from the
  resolver to a socket bound to loopback, over UDP or TCP. A cut that can't be made or proven means no build: the
  task fails with the reason, and the container, which may be half cut, is removed.
- When the build ends, however it ends, Dom checks again that the cut held, then removes the container. Nothing puts
  its network back: whatever the build left running goes with it, and the next task starts a fresh container with
  the usual network. A build whose container could reach out at the end, or whose end check could not run, is
  partly done at best.
- If the container can't be removed, it stays as it is, cut off, and Dom tells the owner in the DM and in his own event
  log. No task runs in it. The next time a desktop task is asked for there, Dom tries the removal again: if Docker
  can remove it now, the task starts in a fresh container; if not, the task is refused with that reason. A container
  counts as gone only when Docker says there is no such container; a Docker error never does. At startup, Dom removes any container a
  previous process left; if that fails while a build was running there, he reports it the same way.
- Plain owner tasks, guest and `self-work` containers, and the check containers are never touched.

What stays reachable during a build: the container's own loopback (the build's servers, and the browser looking at
the app), and the desktop network's gateway, which is this computer's address on that bridge; the desktop firewall
drops new connections to it, as it does for every desktop task. Anything that needs the internet, such as
`pip install` or `npm install`, fails during a build.

Tested on Docker Desktop (macOS) and on a Raspberry Pi (kernel 6.18, Docker 29), with throwaway containers: before
the cut, a loopback-bound DNS query got answers over UDP and TCP and another container on the network answered; after
it, neither did, the internet was unreachable and the API still answered.

**The localhost exception.** The desktop browser never opens local addresses. During a build it may open
`http://localhost:<port>/` (or `127.0.0.1`), on the manifest's port only, to look at the app. Every other local port
stays closed, the sandbox's own API included, and a page that redirects there is sent back to a blank tab.

**The receipt.** When the build ends, however it ends, Dom's code stops the server and commits whatever changed, in
the container. Then the project leaves the container, and Dom checks it with containers of its own, started with the
docker CLI on this computer. Nothing of the desktop container is used: no commit of it, no volume, no process.

- Each check container comes from the sandbox image by its id (resolved once per build, `--pull=never`), so a build
  cannot change it: what a build writes in its own container stays in that container's layer. It runs as the project
  folder's owner (never root) with `--cap-drop ALL`, `no-new-privileges`, Docker's default seccomp profile, a read-only
  root, an empty `/tmp`, no network but its own loopback, no healthcheck, and memory and process limits. Dom's helper
  in it is `/usr/bin/python3 -I`, started under the image's `/usr/bin/timeout -s KILL`, so the container ends a little
  after Dom's own time limit even if Dom is gone. Dom removes it when done, and at startup removes any check container
  (label `dom.check=1`) a previous Dom process left. The commit's files pass through an unnamed file under
  `<home>/projects/.checks/`, not `/tmp`.
- **Reading the commit.** The first container gets the project read-only. It reads the commit HEAD names (Dom reads
  HEAD from the project's files on this computer) and what changed since the build began from git's objects alone,
  through an empty git folder of its own, so no repo config, hook, filter or attribute is read. Each object is checked
  against its id, and links and submodules are left out. It hands back the commit's files as a tar. No project code
  runs in it.
- **Tests.** The second container gets only that tar. Dom's helper writes the files, says it is ready, and becomes
  the test command, with a fresh home and no per-user config. The result is the container's exit code, which Docker
  reports. Whatever the project prints or does inside cannot pass for Dom's answer.
- **Runs.** The app runs from the tar in a third container with `HOST=127.0.0.1` and `PORT`. A fourth, the probe,
  shares only its loopback, not its processes or files. It asks the port for `/` without following a redirect, and
  takes the screenshot with a headless browser whose own sandbox stays on (the probe keeps `SYS_CHROOT` and Dom's
  seccomp profile for it, as the desktop container has). Only a 2xx page counts: a redirect is never followed and
  never passes. No project code runs in the probe.

So a file the build left outside the commit (an ignored `conftest.py`, say) never reaches the checks, and the receipt
counts such files. Nothing still running in the desktop container, and nothing it changed there (a planted
`python3`, a replaced `npm`), can reach them either. The checks use the manifest copy taken when the build started, so
a build that rewrites `dom-project.toml` cannot change how it is judged. The receipt has:

- **Built**: a new commit, with its files and line counts.
- **Tests**: pass or fail with the exit code, or timed out. Test files the build added, removed or changed are listed.
  These come from fingerprints Dom took on the host when the build began, compared with the commit, so they don't
  rest on what git in the container says.
- **Runs**: the port answered with a page (2xx) in the check containers and the probe took a screenshot of it, which
  is sent to the owner with the report.
- **Looks right**: always "not checked by code".
- **Internet**: cut for the build, as Dom checked it from inside the container before the build began; whether it was
  still cut at the end; and whether the container was removed after it.
- The test and run commands the checks used.

A build that changed the repo's own git settings (`.git/config` or a file in `.git/info/`, where excludes and
attributes live) is never done. Neither is one whose project's test files changed between the end of the last build
and its own start. Dom fingerprints the test files on this computer once each build's project is back, and compares
them when the next build arrives. A build that never recorded its end (a crash) counts as a change. A hand edit to the
tests between builds therefore costs one build its "done"; the build after it is judged normally.
Why a check could not finish is shown in fixed words; what git or the project printed stays in Dom's log.

A build is **done** only when every check it asked for passed and the engine also said done. A check that failed
makes it partly done (blocked if the engine said blocked), whatever the engine claimed. The report quotes the receipt
in code's words. Neither the report nor a later reply in the chat may say "tests pass", "it runs" or "built" unless
the receipt backs it; a reply that does is replaced. A claim is matched to the projects the reply names, or else to the
latest build, never to another project's receipt. A denial, condition or doubt before the claim in its own clause
("not all tests pass", "once the tests pass") means it isn't one. The output tail stored with the receipt has secrets
redacted. Changed files with text that looks like a secret are flagged on the receipt.

**What the checks trust.** Docker on this computer, the sandbox image as Docker holds it (by id), and the project's
own git objects, each checked against its id. The commit to check is read on this computer from `.git/HEAD` and its
branch; anything git could read differently (a link, a folder, a branch named twice in `packed-refs`) stops the checks
instead of guessing. They do not trust the desktop container or anything its helper says.
The probe's browser renders the build's own page with its sandbox on, in a container with nothing of the owner's and no
network beyond the app's loopback.

**Size.** A project may hold 200 MB and all projects 2,000 MB (`project_mb`, `total_mb`), dependency folders
(`node_modules`, `.venv`, `__pycache__` and the like) included. Dom measures after every step of a build, and a build
over either cap stops.

**Files and backups.** The dashboard's Files page has a **Projects** root: read-only, `.git` hidden, links and
hidden files not shown. A project shows its recent commits and the checks from its latest receipt. Dom's host process
never runs git on a project, because a repository's own config can run programs (the checks run git in a container
of their own, with no repo config). The commit list comes from the receipt. `dom backup` archives projects the way it does the workspace, without links and without dependency folders.

## Engine B: builds on your subscription

A bigger build (a new app, a refactor, a hard bug) can be typed by your own coding agent, Claude Code or Codex, on
your subscription, instead of by Dom's own hands. It is the same build: the same project, the same start and close in
the desktop container, the same checks and the same receipt. Only the typing moves into a Docker Sandboxes microVM
([Docker Sandboxes](https://docs.docker.com/ai/sandboxes/), the `sbx` CLI). It is off by default
(`[desktop.builds.subscription] enabled = false`), owner-asked only, never on build nights and never for a plugin.

**Every run asks you first.** `start_desktop_task` with `engine = "subscription"` never starts anything by itself:
it puts a **Build on your subscription** card in your DM with the project, its checks and commands, the brief, and its
limits (`minutes`, default 20, and `max_steps` tool calls, default 50). Approve starts that one run; the next needs
its own card. The run is held to the limits the card showed, or the config's if they are now lower. The tap is
recorded with the queued task, and the desktop refuses, and never starts, a subscription build whose record lacks it.
If the turn that asked had read outside content, the card says that too.

**The sandbox.** Each run gets a sandbox of its own, made for it and removed after it (`sbx rm --force`, which drops
its network rules too). Its only workspace is the one project, mounted at the same path as on this computer, with no
clone and no shared skills store (`--skills off`); it has its own kernel and Docker engine and no path to Dom's home,
other projects, the host's Docker or other sandboxes. Its size is `cpus` and `memory_gb`. Before the agent starts,
Dom:

- refuses to go on unless `sbx settings get ssh.agentForwardingEnabled` is `false` (sbx forwards the caller's SSH
  agent into sandboxes by default), and never passes `SSH_AUTH_SOCK` or any of its own keys to `sbx`;
- adds an allow rule scoped to the sandbox for each vendor host (`hosts`; by default `api.anthropic.com` for Claude,
  and `api.openai.com`, `chatgpt.com` and `auth.openai.com` for Codex, which a ChatGPT-plan login needs), then asks `sbx policy check network` that each is allowed and that `github.com`,
  `registry.npmjs.org`, `pypi.org` and `example.com` are denied. If any probe is allowed, the machine's sbx policy is
  broader than the vendor and the run does not start. Each check is read as JSON (`--json`) and needs an explicit
  allowed or denied decision that agrees with its exit code; any other answer stops the run too.

Making the sandbox and proving its network have one time limit together (3 minutes), and so do reading its log and
removing it afterwards. A sandbox whose making fails or times out is removed by name. Removal is retried; a sandbox
that still cannot be removed may hold the project and the agent's processes, so Dom moves the project to
`projects/.quarantine` instead of back home, does not check it, tells you, and the build is not done: remove the
sandbox with `sbx rm --force <name>`, then move the project back if you want it. If even that move fails, the project
stays in its staging folder and that desktop is held (a marker in `projects/.held/<container>`, which names the
sandbox): it takes no task, and nothing sends the project home, until Dom next starts and `sbx ls` no longer lists that
sandbox, or you delete the marker. If the marker itself cannot be written, the desktop is held in memory until Dom
restarts. A marker that names no sandbox (one from before markers named them) is released only
once `sbx ls` lists no `dom-build-` sandbox at all. A hold Dom cannot release is named to you at each start.

Sandboxes are named `dom-build-<id>-<task>`, where `<id>` is a short hash of Dom's home folder, so a Dev instance and
the real Dom on one machine never share or remove each other's. When Dom starts, it removes any sandbox of its own a
build left (a crash, a restart) before any project leaves its staging folder, even with engine B switched off since. If
it cannot (`sbx ls` fails, or a sandbox will not go), the project a crashed engine B build had staged goes to
`projects/.quarantine` (or is held, as above) instead of home, and Dom tells you. This check runs in the background,
so Dom starts without waiting for `sbx`; until it ends, desktop tasks wait (a new one is refused with "still checking")
and no project leaves its staging folder. If the check fails or is cut short, every desktop stays held until Dom
restarts, and Dom tells you so once.

**Moving Dom's home folder.** The `<id>` in a sandbox's name comes from the home folder's path, so after a move (or a
new symlink or mount point) Dom no longer recognises the sandboxes its builds made from the old path and will not
remove them. Before moving it, check that no build is running; after, list the sandboxes (`sbx ls`) and remove any
`dom-build-` one left from the old path yourself (`sbx rm --force <name>`). A held desktop stays held until the sandbox
its marker names is gone.

**The agent.** It runs over ACP with `sbx exec -i` (one process per run, no terminal), with its web tools off
(Claude: no WebFetch or WebSearch, no MCP servers, no settings or `CLAUDE.md` files; Codex: web search off and no
`AGENTS.md`). Its permission requests are answered by policy: reading, editing, moving, searching and commands are
allowed when every path they name is inside the project; the web, a mode switch and anything outside the project are
refused. Each tool call is a step: Dom stops the run at the step limit, at the wall clock, when the same call repeats
six times, or when the project grows past its size cap (checked after every tool call and every 5 seconds). Its last words are kept as its own account, unchecked; it is
asked to end with `OUTCOME: done`, `partial` or `blocked`, and only Dom's checks decide.

**Credentials.** The agent's login is sbx's: an API key stored with `sbx secret set`, or a subscription sign-in made
once (Claude Code's `/login` in a sandbox, Codex's `sbx secret set openai --oauth`). sbx keeps it on this computer and
its proxy adds it to the agent's requests, so the VM, Dom and Dom's logs never see it. Use a login made for Dom, never
your personal one (owner decision, 2026-12-06), and run `sbx` as the user Dom runs as.

**The receipt** gains a *Typed by* line (agent, tool calls, minutes), why Dom stopped it if it did, how many requests
were refused, and what the sandbox reached according to `sbx policy log`. A build whose sandbox reached any host
beyond its vendor is never done, and neither is one whose log could not be read in full (an error, no log, or an
entry Dom does not recognise) or whose sandbox could not be removed. Each run also adds one `subscription` usage row (no dollar cost).

**Setting it up** (once, on the machine Dom runs on: macOS 14+ on Apple silicon, or Ubuntu 24.04+ with KVM):

1. Install Docker Sandboxes and choose the **Locked Down** network preset (`sbx policy init deny-all`).
2. `sbx settings set ssh.agentForwardingEnabled false`, then `sbx daemon restart`.
3. Sign in the agent with a login made for Dom (see Credentials).
4. Make sure the sandbox template holds the ACP adapter (`claude-agent-acp` or `codex-acp`): the sandbox installs
   nothing. Set `template` (and `command`) if it lives in an image of your own.
5. Set `[desktop.builds.subscription] enabled = true` and restart Dom.

## Sandbox responses

Dom asks the sandbox for `Accept-Encoding: identity` and refuses any response
that carries another `Content-Encoding` before reading its body, so the size
limits count the bytes on the wire and a compressed bomb cannot inflate past them.

## Spend

Worker model calls count toward `daily_spend_cap_usd`, `monthly_spend_cap_usd` and the
`desktop` limit in `[area_spend_caps_usd]`. When any of them is reached, a
running task stops with "paused by a spend cap". `[desktop] task_cost_cap_usd`
(default `0.5`, `0` turns it off) stops a single task once its calls cost that much.

The model call that writes the report to you is one more call of the task. It is
skipped, and the plain report is sent instead, when the daily cap or the task
ceiling has been reached. A provider that reports no cost for a call is priced
from its tokens at `[desktop] fallback_usd_per_1k_tokens` (default `0.002`) for the
task ceiling only; the daily cap counts reported cost. Set the price above what
your model really costs, so the ceiling errs towards stopping. A call to a model
endpoint on your own network (a private or loopback address, or a `.local`, `.lan`
or `.home.arpa` name, such as a home-lab vLLM) costs nothing, so a task on a local
model is bounded by its step and time budgets, not by the dollar ceiling.

## Budgets and how a task ends

A desktop task has a step budget (a step is a tool call or a model turn) and a working-time budget:

| Task | Steps | Working time |
| --- | --- | --- |
| Yours | `[desktop] max_steps` (50) | `[desktop] max_minutes` (20) |
| A group's or friend's | `[desktop.guest] max_steps` (unset: yours) | `[desktop.guest] max_minutes` (10) |
| Dom's own | as planned | as planned |

Time spent waiting for you (a log-in handoff, a permission card, a budget card) is not working time. With each result the
model is told what is left, such as `[step 12 of 50, 8 min left]`, so it can plan and finish in time.

**Extensions.** When one of your tasks first runs out of steps or time, Dom normally adds the starting step
budget and the matching share of working time. If he needs more, you get a **Keep going** or **Wrap up now**
card in your DM. No answer wraps up the task.

**Builds you request.** With the default budget, Dom can go from 50 to 100 steps automatically. At step 100
he can continue to 150 without a card only if a new check passed in steps 81–100 and working time remains.
This adds no time or spending allowance. If you set a larger starting budget, the first automatic extension
still stops at 100. A starting budget of 100 goes straight to this decision. Smaller budgets keep their
earlier approval points.

A first pass of the project tests, plugin self-test, browser checks or page acceptance counts. Repeating
a pass, writing files or saying the build is nearly done earns no extension. A later failure of that check
or a change to the brief retires the pass. The owner events explain why Dom continued, and the final report
shows the total steps he added automatically.

**Renewing a build.** At 150 steps, the desktop builder needs your approval for every additional 50 steps,
even if checks are passing. Each **Continue +50** button works once and only for that decision. There is no
fixed number of renewals. Choose **Wrap up now** or leave the card unanswered to end the build with a report.

The card shows draft checks, outstanding verification, steps used, working time and estimated spend.
It also shows how much time approval adds. With the default settings each renewal adds 20 minutes.
With custom settings the time is proportional to the extra steps, up to one starting time allowance.
Spend ceilings and loop protection remain in force across renewals.

**Other tasks.** Ordinary desktop and guest tasks stop at three times their starting budget or 150 steps,
whichever comes first. Guest tasks get one automatic step extension, then a card. Their time never
increases. Running out of time ends guest work without a card. Self-directed tasks keep their planned
budgets. Subscription agents keep their separately approved limits.

**Wrapping up.** A task that is out of steps with no extension left, close to the end of its working time (the last
15% of its starting time is kept back, at most 3 minutes; a tool still running then is stopped), or at its cost ceiling,
makes one last call, which may only report: what it found, how far it got and what is left. The task's own calls stop
when it has spent 90% of `task_cost_cap_usd`, so the last call still fits under the ceiling. If even that call gives
nothing, the task fails with the reason.

**Repeating itself.** The same tool call with the same arguments and the same result three times in a row, and the model
is told so. At six, the task is wrapped up as blocked, with no extension. For `click`, `press`, `scroll` and
`save_screenshot`, whose replies only say that they ran, the screen afterwards must be unchanged too. A call that waits on
purpose (the log-in handoff, or a shell or Python call that runs `sleep`) is never counted as a repeat.

**Submissions Dom can't confirm.** After Dom tries to submit a form, he holds clicks, `Enter` and `Space` until the site's
own record shows the submission was saved. He can still read, scroll and open another address.

For a game such as a word puzzle, Dom can make a different guess after the page reacts. He looks for English game
instructions and controls, watches the same page for at least 1.5 seconds and checks for signs of a write. If the page
ignores a known guess he waits at least five seconds. Some sites can send data in ways the browser check misses.
Dom remembers earlier guesses during the task and refuses repeats even if he saw no write. Changing from the
keyboard to an on-screen Guess button won't submit the same answer twice. In a numbered quiz the same answer
can be valid on a new question. Even an unrelated write from the page can keep a guess on hold.

After three refused presses, Dom can ask you to **Check a submission** once per task. The card names the site and
what he tried to submit. Check the original page and tap **Done** there. If Dom knows the previous guess and reads
the same game page again, he can try a different guess. A form, payment or draft stays held. Dom can ask you to
sign in on a separate page to see the receipt. Finishing that sign-in leaves the original submission on hold.
If you don't answer or Dom keeps trying a blocked action, the task ends.

For these games Dom quotes the new result he can verify on the page. A message like “5 guesses left” shows
progress. Dom needs an ending such as “Solved in 3 guesses” to mark the game done. If he had to continue after
a possible write, he can only report partial progress or a block.

Tasks from groups and friends, and Dom's own tasks, can click only links and
type only in a search box, so none of this applies to them.

**Done, partly done, blocked.** A task finishes by saying which: done (everything the brief asked, checked), partial
(some of it is left) or blocked (it could not do it). A task that was wrapped up is never done, whatever it says. Reports,
`/tasks`, `/ownwork`, the Work page and what Dom remembers show **Partly done** or **Blocked**; under Dom's own report of
such a task a plain line says it too. A skill is proposed only from a task that finished as done.

**Model interruptions.** If the desktop model times out after any configured fallbacks, Dom stops and reports
the interruption without asking the same route for a summary. Build checks can still run locally on saved work.
When the working time runs out before even the first model reply, the task stops without requesting an extension.

**Long tasks.** The newest 10 tool results are sent to the model whole. Once more than 30 are whole, Dom shortens
the older ones to about 600 characters in one batch. For large pages this can happen sooner, when the whole results
exceed 120 kB and at least 10 are old enough to shorten. This keeps requests smaller without rewriting the prompt
cache after every action. An approved skill the task opened stays whole. Only the text of old results changes. The model's own replies, thinking
included, go back as they were. A task whose step budget is over 50 (a larger `max_steps`, or an extension that takes it
past 50) prunes old results instead of cutting them: past the newest 10, each becomes one line naming the tool it came
from. It prunes before the budget goes past 50, not after.

**Keeping track during a build.** Once old results are pruned, Dom's own builder keeps a short reminder of
which draft checks ran, when they last passed or went unconfirmed, and what still needs checking. It uses
fixed check names and step numbers. A change to the brief clears it. Edits can invalidate earlier results,
so final verification still checks the actual build. The reminder lasts only for this attempt.

For builds you request, the worker also compares the last six actions for short cycles and repeated
unconfirmed checks. It can log one observation per attempt alongside the next check that passed and the
reported outcome. This diagnostic stays out of the builder's instructions and never changes the budget,
permissions or loop guard.

## Dashboard handoff

Set `[web].public_url` in `config.toml` to the HTTPS base URL of the
authenticated dashboard. Dom uses it for the Open Desktop button in the owner's
handoff message (it adds `?container=<name>` for a container other than `default`).
That link opens the full-page live viewer (`/desktop/vnc/index.html`) directly; its
back link returns to the Tasks page, whose Open live viewer button opens it again. The viewer shows the live browser host, handoff countdown,
Done button, local zoom and pan, one-finger scroll mode, a remote key bar,
explicit Copy/Paste buttons, fullscreen, and Phone mode (`800x600` via the
sandbox API, automatically restored to `1280x1024` server-side at Done, cancel,
timeout, or restart). The remote clipboard is never pushed automatically to your
device and is cleared server-side when the handoff ends. When the remote browser
focuses a password field, the viewer switches its Type field into password mode
automatically; typed passwords are sent only as VNC keystrokes, never through
the sandbox API.

The handoff message names the site the browser was on and when Dom looked, for
example "browser was on login.example.org at 14:05" in the configured timezone.
If the sandbox marks no tab as active it says "an unknown site". Treat the host as
a hint: check the live view before you enter anything.

## Desktop permissions and saved logins

Desktop actions are governed by per-action policies (`Ask`, `Allow`, or `Never`)
and per-site rules under **Settings → Access** (`/app/system/access`):

- **Visit unfamiliar sites** (default `Allow`): gates `browse`, and any page a click, key, form, redirect or late navigation reaches: each task remembers the sites it was cleared for, and a page tool that finds the browser on any other site gets the same check (`Ask` raises a card, `Never` and a rejection close the page). A permission card's wait does not count against the task's time.
- **Fill saved logins** (default `Ask`): every new site asks before filling, with **Allow once**, **Allow always**, and **Reject** buttons in the owner DM and on Waiting for you.
- **Type a saved secret** (default `Ask`, never `Allow`): an owner task can type one of your saved secrets, by name, into a password field on an HTTPS page. Each one asks first; **Allow always** on the card allows that one secret on that one site (an allowance under Settings → Access → Allowances). An allowance skips the card only in a task that has read no other site. `Never` turns it off, allowances included. Tasks for a chat and Dom's own work never get it.
- **Download files from desktop** (default `Ask`): gates exporting non-screenshot files out of the sandbox.
- **Upload files** (default `Ask`): gates uploading sandbox files to a web page (`Never` also discards staged `/desktop` inbox attachments).
- **Background work** (default `Allow`): gates Dom's self-directed Own work tasks (`Ask` sends a silent card before each task launches; `Never` turns planning and execution off).
- **Build nights** (default `Ask`, never `Allow`): every build night asks first, with no **Allow always** button; `Never` stops the plan from offering builds. Only matters with `[self_work] build_nights = true`.

Saved logins are encrypted at rest in SQLite with AES-256-GCM using `DOM_MASTER_KEY`
in `DOM_HOME/.env` (mode `0600`, auto-generated on first write when no encrypted rows
exist, rotatable from **Settings → Access** while Dom runs or via `dom rotate-key <home>`
while Dom is stopped — the CLI refuses if `ready.json` points to a running Dom process; stop Dom, or delete
a stale `ready.json` if Dom is not running).
When approved, Dom re-reads the active tab's URL from the sandbox browser's tab list
immediately before typing the username and again before the password, and requires it to
be `https://` on the saved site and to name the same host as the page's own report. The tab
list is the trust anchor: a page's JavaScript can forge anything `/v1/browser/page/evaluate`
returns. As a second layer, Dom verifies via `/v1/browser/page/evaluate` at the same two
points that `document.hasFocus()` is
true, the top-level `window.location.href` is `https://` (default port 443) on the saved
login's site, the active element is the expected top-level input, and any enclosing form's
`action` stays on the matched site. Keystrokes go strictly as RFB `KeyEvent` frames over
`/websockify` with `websockets` frame logging silenced. Dom checks after typing that focus
did not leave the same password input (aborting, clearing, and alerting the owner DM if
stolen), always submits with `Enter`, clears any leftover password value over VNC if the
field remains populated after submit, makes a best-effort attempt to erase the typed
password over VNC if a check fails or the task is cancelled after typing and before the
submit (it cannot if the sandbox is unreachable), and registers the username and password in a per-run
redaction set applied to all tool results, `read_page`/`look` text, `finish`/wrap-up
reports, turn logs, traces, and usage rows for the rest of the task. What is guaranteed:
Dom never places the plaintext password into model prompts, tool arguments/results, traced
sandbox HTTP requests, turn logs, traces, usage rows, or Python logs, and self-directed
tasks never see or use saved logins. Residual risk: a malicious page script can lie about focus and field state to the
second-layer check (the tab list still pins the origin), and a compromised or malicious page on the
matched origin itself (or a compromised sandbox container/shell tool during an owner task)
still sees keystrokes typed into Chromium and could transform/render them visually or steal
session cookies after login.

Typing a saved secret (`type_secret`) takes the same path as the password of a saved login, with these
differences. Nothing is submitted: the task saves the form itself. A value shorter than 4 characters (too short to
redact) or one holding a line break, tab or other control character (which would press Enter or Tab mid-value) is not
typed. The tab list is read again after typing, as well as before. Once the value is in the field, the secret is
**live**: until the tab moves to another address, or the page's password fields are empty, the task can only click
(to save or submit), browse away, type another saved secret, or finish without files. Everything that could read the
field back is refused: `run_python`, `run_shell`, `read_file`, `write_file`, `look`, `save_screenshot`, `read_page`,
`list_elements`, `fill`, `press`, and `finish` with files. This matters because redaction only catches the exact value:
a script that read the field through the browser's debugging port and printed it spaced out, reversed or in hex would
get past it. A field turned into plain text by a "show password" button still counts as live, and so does any page
while a second tab is open (a popup the click opened: the field check cannot tell which tab it read, and the debugging
port reads them all) or the tab list cannot be read. However the task ends (finished, cut short, cancelled or crashed),
a task that typed a secret closes its page; if it could not (Dom stopped mid-task, or the browser failed), the next
owner task closes it before anything else.

See [the credentials and permissions security spec](../superpowers/specs/2026-11-27-credentials-and-permissions.md)
for the full threat model, key-rotation protocol, and E101 secure secret request flow.

## Desktop tasks for groups and friends

A person in a group or a friend's DM may ask for something that needs the web ("when does the garden open?"). If Dom
cannot answer directly, Dom may propose a small desktop task (`request_guest_desktop`, offered only in those chats,
never in your DM). The asker hears "let me check" in Dom's own words, and you get a card in your DM:

- the chat, who asked, and their request (marked as untrusted text);
- the limits: steps, minutes, and spend per task and per day for that chat;
- **Allow for today**, **Today + 3h screenshots** and **Reject**. There is no Allow always, and `guest_desktop` under
  Settings → Access can only be Ask or Never (Never turns the feature off). A card nobody answers expires after 15 minutes.
  On Reject or expiry the asker hears a kind, vague no, with no reason and no mention of you.

Only after you allow it does the task run, one at a time: a guest task waits behind an owner task, but a second guest request while one runs is declined (the asker hears the same kind no).

**Day pass.** Allowing a chat's request also gives that chat a day pass: until midnight in your timezone, its further
requests run without a card. A pass adds nothing a guest task can do: every guest task is read-only, and logging in,
uploading, downloading and forms other than a search box stay impossible (see below). The limits stay too: one task at a
time, six requests a day for a chat, and the chat's spend ceilings. **Today + 3h screenshots** also lets its tasks send
screenshots for `[desktop.guest] session_hours` (3), and a pass that would end sooner lasts that long. You get a short
notice with a **Revoke day pass** button when a pass starts, and the notice at the end of each of the chat's tasks shows it
with the same button while it runs. In your DM, Dom's `guest_desktop_access` tool can also check, revoke, or grant a pass
of its own for a few hours. A pass is stored, so it survives a restart, and each task it starts is listed in the
permission history under Settings → Access. Each guest task that starts on a pass, with no card, sends you one silent line
in your DM: which chat, the brief, and a **Revoke day pass** button. The pass starts only once the allowed task has been queued. **Revoke day pass**
also cancels that chat's task that is still waiting to start, and the chat hears the same kind no. Setting
**Desktop task for a chat** to Never ends every pass. The buttons on the dashboard show the configured
`session_hours`.

When a guest task ends partly done or blocked, the chat is sent a fixed last line, "I only got part of the way." or
"I got stuck.", so it is never told a task that fell short finished.

**Where it runs.**

- The local host runs a container named `guest`, **started fresh for each task and removed when it ends**, however it ends
  (an answer, a failure, the time limit, a cancel or a crash), before anyone is told how it went. A restart removes one a
  dead process left. It has **no browser profile mount** (the profile lives inside the container and goes with it, so
  one chat's cookies and sessions never reach the next), **no saved logins**, **no workspace** (the shared folder is not
  mounted even with `share_with_chats` on) and none of your sessions. The same firewall probe runs before it starts, and
  the network guard of self-directed work runs from inside it. Your own tasks can't use the name `guest`.
- A remote host runs a guest task only when it is a dedicated guest host: a `[[desktop.hosts]]` entry with
  `guest = true`, which also needs `remote_isolation_confirmed = true` (you have checked it cannot reach your LAN or the
  Dom host). Such a host never runs your own tasks, and Dom resets it (`about:blank`, browser storage and cookies,
  clipboard and temp files) before and after every guest task, because Dom cannot recreate a remote sandbox's browser.
  An ordinary remote host never runs a guest task, and `guest = true` on a local host is refused when the configuration
  loads.
- It shares the desktop bridge, so it starts only while every other local container is stopped, and nothing starts beside
  it. On the Pi (one container at a time) a guest task **waits** behind your own task for up to
  `[desktop.guest] queue_minutes` and then gives up; an idle container of yours (no task) is stopped to make room. While a guest task waits
  or runs, a task you ask for is refused with "Dom is on a task for a chat" and you can ask again when it ends.
- The usual free-memory floor applies to the guest container (1600 MB plus `min_free_memory_mb`); a task waits until there is room.

**What the task can do.** It gets the same read-only browser as self-directed work: any public web page (no IP
addresses, LAN names or ports other than 80 and 443), links as the only clicks, a search box as the only form, and
scrolling keys, and reads pages as text (no screenshots or `look`). It has no shell, no files, no uploads, no handoff, no saved-login fill and no
`request_secret`; each of those is refused in code. A site you set to Never under Settings → Access stays blocked, and that is checked after every
page action, so a link or a redirect to one ends in a refusal and a closed page, and the model never reads its text. Ask counts as Never
for a guest task: it never raises a card.

**Limits.** `[desktop.guest]`: `max_steps` (unset: the same as your desktop's `max_steps`, set it to give guest tasks their own), `max_minutes` (10), `task_cost_cap_usd` (0.25) and
`daily_cost_cap_usd` (1.0, per chat), plus `queue_minutes` and `enabled`. Spend is recorded under kind `desktop` for the
asking chat and counts toward `daily_spend_cap_usd`, `monthly_spend_cap_usd` and the `desktop` area limit; when any is
reached the task stops, and what Dom says about it (the answer, or a kind failure) is held to the same limits: at a cap the chat gets a fixed line and no model call is made. A chat can have one request waiting at a time and six a day, and three cards can wait for you at
once. The limits show on the Desktop hosts line of Settings.

**What comes back.** Only a final answer that Dom writes from the task's result, as text, in the chat, and at most two PNG
screenshots of a public page when the chat has them allowed (`allow_screenshots`, or a screenshot window you gave it).
Never another file, page text or the browser's history; web addresses are stripped from the answer, and it is checked against your
private notes before it is sent. If it cannot be written the chat gets a plain "couldn't get you a good answer". **You** see the whole task on
Today → Tasks as usual, marked as a guest task with its chat and who asked, and get a short notice when it ends. A guest task can get more steps (once by itself, then a card in your DM) within its original time limit, and a task that only got part of the way tells the chat so ([Budgets and how a task ends](#budgets-and-how-a-task-ends)).

**Starting one yourself.** In your DM, Dom's `guest_desktop_access` tool has a `run` action: Dom proposes a task for a named
group or friend's chat from a brief Dom writes. The brief goes through the same checks as one a chat asked for, and then
**you get a card** in your DM showing the chat (its title, group or friend's DM, and its id, so two chats with one title
are told apart) and the exact brief, with **Allow once** and **Reject**. It gives no day pass and offers no screenshot
window, on Telegram or on the dashboard's Waiting and Access pages, and Dom refuses one if asked:
the brief goes to a public web search, so a private detail must not ride along unseen. Only a brief you allow is queued,
exactly as written on the card; a rejected or unanswered card queues nothing and the chat is told nothing. The same limits
and one-at-a-time rule apply, and it always runs on the guest container, never on yours. Use it to retry a guest task from
your DM; `start_desktop_task` is for your own desktop. The answer goes to that chat.

**Guest desktop files.** A guest task's container is removed when it ends, so the screenshots it sent are kept for you,
but only after the chat actually received them (a picture whose Telegram send failed is never listed as sent). They go to
`guest-desktop/` **beside** the instance home, in a folder of this instance (homes that sit side by side never share
one), and one folder per task named by a random token stored with the task's row, never by its number. That folder is
never inside the workspace, never mounted into any container and not in `dom backup`. Only PNG files that decode, with a
sane size, are kept (a valid header and signature are not enough), and a task you delete while its pictures are being
saved leaves no folder behind. Every folder is opened without following links and read, written and deleted relative to
that open folder, so a link planted in the store cannot lead out of it. Under Work, then Files, then **Guest desktop** you
see each task's chat, who asked, the request and its pictures, and can open, download or delete a picture, or all of a
task's. They expire after `[desktop.guest] keep_artifacts_days` (14; zero keeps none): a picture past that is refused even
before it is swept, and a daily job sweeps them, so the limit holds when nobody opens the page. The oldest tasks go first
when the folder passes 200 MB. Deleting the task on the Tasks page moves its pictures into `.deleted/` inside the same
store (not into the deletion archive under `backups/`, which would keep them longer), where they leave the view at once and
expire on the same schedule. The view's API (`/api/guest-files`) is separate from the workspace's (`/api/files`), so
neither can reach the other's files.

**Pages drawn on a `<canvas>`** (maps, charts, games) have no text to read. Your own tasks are told to call `look` or
`save_screenshot` once instead of spending steps on `read_page`; a guest task has no `look`, so it says plainly that it could
not read the page.

**Privacy, in code.** The brief is what the model wrote in that chat's turn, at most 300 characters. That turn's prompt holds only what code
scopes to the chat (notes by their chat tag, never `private/`, your DM or your journal), so there is nothing of yours for a brief to restate; Dom
also refuses a brief that repeats a line of your private notes or an instance credential, whatever the prompt said. The worker gets only a fixed prompt and the brief:
no soul, notes, skills, repository note or history. The task's row belongs to you, so its brief and result are on your dashboard, and the
notice and the owner event that mention it fence the chat's words as untrusted.

## Self-directed work

With `[self_work] enabled = true` (the default), a local desktop host and a decisions
model (`[models.triage]` with its key), Dom may
plan a small piece of reading during nightly reflection, in the hour before he
sleeps: one task a night, or up to three with `max_tasks`. He reads public sites in
the browser, finding pages with search, and keeps notes in files if he likes. Each
task records its goal, why, the tools it will use, any sites it names in advance (at
most four, or none), and a time and step budget. Every task can read the pages it
opens (`browse`, `read_page`, `list_elements`, `scroll`, `look` and
`save_screenshot`), and gets at least 25 steps and 15 minutes, or `max_steps` and
`max_minutes` if those are lower (40 and 30 by default). Its report may only say
what the pages said, not facts from the model's memory. Planning nothing is fine.
Set `enabled = false` to turn it off; see
[Configuration](../reference/configuration.md#self-directed-work) for the limits.

**Where the topics come from.** The planner reads `SOUL.md`, the public notes
(`memory/MEMORY.md` and `memory/WORLD.md`),
the last two days of messages in approved groups (what the public reflection may
read) and the last two days of your DM with him: what you and he wrote, not the
event notes Dom keeps there (task results, for one). So an idea may come from your
own life, but it has to leave as a general public topic and passes every check
below. It never reads `private/` or a friend's DM. In place of earlier
plans it gets a short list of the topics read in the last 14 days, one line each,
and is told to pick something new or go deeper from another angle, never the same
page again.

**Search.** When web search is set up, each task also has a `search` tool. Dom's host
runs the query through the same providers as his chat search (SearXNG on your
network first, if configured, then the fallbacks); the sandbox itself never reaches
them or your LAN. Results are fenced as untrusted content. A task may open the
sites its own searches returned, besides the ones it named, with at most five
searches, each counting as a step. Typing into the search box of a site it found is
one of those five. A search engine in the results (Google, Bing, DuckDuckGo, a
SearXNG instance, any `search.` address and the like) is left out, so searching
always goes through your host. Without web search, a task must name its sites.

**You see the plan first.** Dom sends a short notice to your DM ("Tonight's own
work: 1 thing", one bullet per task, and a Review on dashboard button when
`[web].public_url` is set). The reasons, tools, sites and budgets are in the
dashboard's task list (Work, then Tasks; and the home view, while anything is
planned or running), each task with Cancel in its details; `/ownwork` lists and
cancels them in Telegram too.

**It runs overnight.** A task starts no sooner than `delay_hours` after the
announcement, and only while Dom is asleep with nothing else going on: your DM is
asleep, you haven't written in any chat in the last ten minutes, no chat is online
or mid-reply, and no desktop task is running. A task that has not started within a
day expires, so keep `delay_hours` short enough to end during the night. The next
night's plan replaces any leftovers; if a task announced during the day (one you
said "Let's do it" to) is still waiting, Dom plans nothing new that night.

**It makes way for you.** Once you write in any chat, Dom wakes or a chat comes
online, a running task stops before its next model call and gets one last call to
report what it has, so it doesn't compete with your morning chat for the model. It
ends partly done. One stopped before its first step goes back to waiting
for a quiet night.

With **Background work** set to `Ask`, the approval card arrives without a sound at
the time the task would have started and stays open until the task would expire. An
allowed task still waits for night like any other. Your answer is kept through a
restart, and the task then has a day from your Allow, so one you allow in the morning
runs the following night.

Results, with any screenshots, appear in the task list; your DM gets one short
silent notice ("Done: <task>", "Partly done: <task>", "Blocked: <task>" or
"Stopped: <task>", the first sentence of the result tagged as an unchecked web
summary, and a link), waiting for you in the
morning. Finished tasks (and their saved screenshots) can be deleted from the task
list or with `/ownwork` after moving them into the deletion archive; planned or
running tasks must be cancelled first. A task that runs out of steps or time, or
repeats itself, gets one last call to report what it found; with a report it ends
partly done (or blocked), and keeps the screenshots it names. Self-directed tasks never message anyone else.

**His journal hears about it.** The next public journal request gets each task
finished since the last one: its goal and the first two sentences of its result,
marked as an unchecked web summary. They are checked like a search query first and
left out if not cleared; see [The nightly journal](../reference/memory-files.md#the-nightly-journal).

**What is enforced in code, not just asked for in the prompt:**

- Tasks run only in a local desktop container named `self-work`, never on the Dom
  host and never on a remote host. Its browser profile is deleted before every task,
  so there are no logins to use, and the worker has no `handoff` tool, so it cannot
  ask for one. The default container's profile (your logins) is never touched. If you
  run your own desktop task in the `self-work` container, any logins you make there
  are wiped before Dom's next self-directed task; use another container for those.
- Containers share the desktop bridge, so a self-directed task starts only while
  every other local container is stopped, and no other container may start while it
  runs (cancel it in the task list to free the desktop).
- The worker gets only the desktop tools the plan named, from the browser tools,
  `read_file`, `write_file` and `finish`. There is no shell and no Python: those run
  as the same user, with the same files and screen as the browser, so they could
  drive it past every rule below. Plugins, the T3 bridge, skills, skill proposals and
  core-change briefs are not available either.
- A task names at most four sites in advance, shown on the dashboard. They are
  public hostnames: no IP addresses, LAN names or public suffixes shared by
  unrelated owners (`co.uk`, `me.uk`, `eu.org`, `github.io`, `blogspot.*` and the like). The browser may open
  only those sites and their subdomains, plus the exact hosts (with or without
  `www.`) of results its own searches returned, on ports 80 and 443, and only through
  URLs that browsers and Dom read the same way (no `\`, `@`, `%` or whitespace in
  the address part). A search result with an IP address, a LAN name or a
  wildcard-DNS host is left out. A page that goes anywhere else, by a click or a
  redirect, is closed; if it cannot be closed, the task stops.
- Your site rules apply to what a search finds. Such a site is opened only if
  **Visit unfamiliar sites** resolves to `Allow` for it (nobody can answer an `Ask`
  overnight) and neither it nor a parent domain is set to `Never`.
- Nothing private leaves as a topic. A plan's goal, reason and sites, and every
  search query, text typed into a search box and query written into a web address (a
  search result's own address aside), are refused if they hold a credential, an email
  address, handle or long number, a line or term of your private notes, the name
  or handle of anyone Dom knows, or five words in a row copied from the approved
  groups or your DM (a query is held to the last two days, and to the two days its
  plan read). With the Jev leak check on, Jev must also score them as revealing nothing
  private, and no answer counts as a refusal. With it off, one-word terms from your
  private notes are refused too. A refused plan is dropped, and the log says how many
  were and why, without their words; a refused search costs the task a step.
- Whole names and handles are always matched. A single word counts only when it comes
  from a name that reads as a person's own (up to three words of letters, not
  starting with "The") and isn't an ordinary English word, so a display name like
  "The Space Cat" or a handle like `music_lover` doesn't rule out space or music.
  These checks still err toward refusing.
- No sensitive personal topics. Because an idea may come from a group chat or your DM and a task
  doesn't record where it came from, the decisions model (`[models.triage]`) is asked
  about every plan (one call for the whole plan) and every query: anything about
  health or medicine, mental health, legal trouble, money or debt, sexuality or gender
  identity, religion, or pregnancy and fertility is refused. No answer counts as a
  refusal, so without a decisions model Dom plans no reading of his own.
- The only form is a search. `fill` takes up to 120 characters through one simple
  selector (no lists, pseudo-classes or combinators) that reads as a search field and
  not a login field, and only on a page whose element list shows a search box.
  `press` takes scrolling keys and Escape, and Enter only right after a search was
  typed. `click` takes only the index of an element that the page's element list,
  read just before the click, shows as a link to a web address; never a selector,
  a button or a `javascript:` link. A link click may still run the page's own
  JavaScript; with an empty profile and no logins that is accepted as low impact.
- `read_file` and `write_file` work only under `/tmp` and `/home/gem/outbox`, after
  resolving `..` and symlinks. Only a path that already reads as under those folders
  is resolved, quoted, by the sandbox.
- The step and time budgets stop the task when exceeded.
- The plan runs only once its announcement reached your DM. If the message cannot be
  sent, the tasks are refused. If another container starts just before a task does,
  the task goes back to waiting (and still expires after a day). The summary Dom
  sends you when a task finishes is labelled as a summary of web content and has its
  links and user mentions removed; the full result is on the dashboard.

### Network guard

Before every self-directed task, right after the fresh container starts and before
any page loads, Dom checks the network **from inside that container** through its
own shell. The check must show that:

- the public `probe_control` address connects,
- every `lan_probes` service, the Docker host's own LAN address and the container's
  gateway (on port 22 and the dashboard port) time out,
- no sampled private address (the first address of each private, shared and
  link-local range) answers.

A timeout counts as proof only for a target that answers from the Docker host itself:
a switched-off `lan_probes` device times out whether or not the firewall is there. Every
host address and at least one `lan_probes` service must prove the block, so probe a
service that is always on, such as the router. On Docker Desktop (a Mac) the gateway
is inside Docker's VM, which the Mac cannot reach: it must still time out in the
container, but it is not held to the proof, while the Mac's own address still is, so a
Mac with no LAN address (a full-tunnel VPN, a public address) is refused. There
the name Docker Desktop gives the Mac inside containers must not answer either.
The startup firewall check for every local container applies the same rule to `lan_probes`.

If any of this fails, or the check cannot run, the task is refused, nothing else
runs, and Dom tells you why in your DM. The result of the last check is stored and
`dom doctor` reports it under "self-directed work". Owner-requested desktop tasks are
unchanged.

The blocking rules are the same `DOM-DESKTOP` firewall the local desktop already
needs. Dom runs unprivileged and cannot install it; install it once as root and
reapply it at boot (see [Reapply at boot](#reapply-at-boot)):

```sh
sudo /path/to/dom desktop-setup /path/to/dom-home --yes
dom doctor /path/to/dom-home
```

The planning call sends the public soul and notes, recent messages from approved
groups and from your DM, and the topics of the last two weeks' tasks to the chat
model. Nothing from `private/` files or a friend's DM
is used, and the worker's brief holds only the plan.

### Build nights

With `[self_work] build_nights = true` (off by default), a night's one task may be a
build instead of reading: Dom continues or starts a small project of his own in
`projects/own/`, with a short brief, the checks it must pass (build and test, build
and run, or all three) and, for a new project, the test and run commands. Plugins
are never built this way. A build is the night's only task.

**You approve every one.** Each build night raises a **Build nights** card in your
DM and on Waiting for you, whatever **Background work** says: the goal, the
project, the checks, and the project's manifest (its commands and port). A card
too long to show whole in Telegram can only be rejected there; approve it on the
Waiting page, which shows all of it. There is no **Allow always**; set the action
to `Never` to stop them. A night nobody approves never starts.

**How it runs.** The build is an ordinary build (see [Builds on Dom's projects](#builds-on-doms-projects)) on the
`self-work` container, run by the home model: never a subscription agent. Before
the engine's first step the container gets an empty browser profile, sees only
the one project, and is cut off from every network, which Dom proves from inside
it; it is removed when the build ends. Nothing is installed: the project uses
what the sandbox image has. The browser may open only the project's own app on
`localhost`. The workspace is never mounted.

**What counts as done.** Dom's code writes the receipt, as for any build. A receipt
that says done is checked again from scratch on the same commit once the project is
back on the host; if the second run disagrees, the night is not done and the
receipt says why, as it does if the second run never finishes. A night that stays
done is a **finished piece**: the commit's files as a download, its screenshot, and
the opening of its README, under **Library → Finished pieces**. The download holds
the commit's regular files only, and is kept only if every file, and every file's
name, passes the secret scan whole: a hit, a file over 1 MB or a commit over 20 MB
keeps no download, and the receipt says why.

**What you hear.** A finished piece sends one silent "I made a thing" message with
its screenshot, the checks Dom's code ran, and his own words marked as unchecked.
Anything short of done sends the usual short summary. The next journal gets one line
from the receipt, as Dom's own work; nights spent on your goals stay out.

### Studio on the desktop host

If this host also runs the studio, include the studio port in its isolation sign-off. From a sandbox, verify that the studio is unreachable through the host LAN address, container host alias, VM gateway and local DNS name. Test from an unlisted LAN peer as well. Set `remote_isolation_confirmed = true` only after all the isolation checks pass.

Match Studio's desktop reservation to the host's container limit and memory per container. Studio already keeps
16 GiB free. Its own `[desktop].min_free_memory_mb` reserves **additional** memory. Copying a 16 GiB host minimum
into that field would reserve 32 GiB before counting any containers or render memory. Leave the desktop host's
own minimum in place. See the [Studio settings](../../studio/README.md).

## Try a desktop task

Set `[desktop].mode` to `"local"` to use Docker on the Dom host. Choose a bridge subnet and set the LAN probes as described above.
Preview `dom desktop-setup <home>`, then apply it with `--yes` on the Docker
host under an account permitted to manage the firewall. The sandbox and probe
images must already be present. Pull the 8.4 GB sandbox image by itself from a
detached terminal session such as `tmux`. Wait for it to finish before running
other disk- or memory-heavy work.

For a desktop on another host, use `"remote"`, configure its URL and API key,
and confirm that the remote sandbox cannot reach your LAN or the Dom host. In
either mode, use `dom doctor` to check the local configuration. In the owner DM,
ask Dom to do a desktop task, then use `/tasks` to check its progress. A login
handoff needs the authenticated dashboard URL in `[web].public_url`.
