# T3 Code bridge

Dom can install a dedicated T3 Code user service on Linux. Through it, the
Telegram owner can inspect projects and recent coding activity on linked machines
from their DM. Thread messages are treated as untrusted text. Sending a message
to a thread requires a tap that confirms the destination and the exact message.

## Install the user service

Extract the Linux ARM64 Node.js 24 tarball into `~/.local/node` so that
`~/.local/node/bin/node` and `~/.local/node/bin/npm` exist. Use the
[official Node.js downloads](https://nodejs.org/en/download).

Set the T3 Code version, Node path and local port in the Dom home's `config.toml`.
Set `enabled = true` after `dom t3-connect` has signed in (see below).

```toml
[t3]
enabled = false
port = 39731
version = "0.1.10"
node = "~/.local/node/bin/node"
auto_update = true
ignore_scripts = true
```

Install the package at the matching version-specific prefix. The command
function below also sets the runtime cache location used by the service.

```sh
export PATH="$HOME/.local/node/bin:$PATH"
t3_version=0.1.10
npm install --prefix "$HOME/.local/t3/$t3_version" --save-exact "t3@$t3_version"

t3_dom() {
    T3CODE_HOME="$HOME/.t3-dom" "$HOME/.local/node/bin/node" \
        "$HOME/.local/t3/$t3_version/node_modules/.bin/t3" "$@"
}
t3_dom --version
```

Preview the unit, then use `--yes` to write, reload and enable it. Substitute
your Dom home's path.

```sh
dom t3-service path/to/dom-home
dom t3-service path/to/dom-home --yes
```

The service binds to loopback and uses `~/.t3-dom` for T3 Code state. It
disables project creation from the startup directory and limits its memory:
above 550 MiB (`MemoryHigh`) the kernel slows it down, and at 600 MiB
(`MemoryMax`) it is killed. Keep the Pi dedicated to the bridge. Leave its
project list empty and coding providers disabled. To change the port or version
of a running service, reinstall its unit and restart `t3.service`.

To change the memory limits for one machine, use a drop-in, not an edit of the
unit: `systemctl --user edit t3.service` writes
`~/.config/systemd/user/t3.service.d/override.conf`, and its settings win over
the unit's. `dom t3-service` and the updater rewrite only `t3.service`, and
never read, change or remove `t3.service.d/`.

## Updates

Once a day, in the quiet hours (04:00 to 06:00 in your timezone, never straight
after Dom starts), Dom checks npm for a newer T3 Code. It acts only when
`[t3] enabled` is on and the unit is installed. It never takes a prerelease or a
release that is less than 7 days old, and installs the newest eligible one
**in the same 0.MINOR** (0.1.x to 0.1.y). Anything bigger, such as 0.2.0, comes as
a card with **Update** and **Skip**, once per release; so does every release if
you set `auto_update = false`. It waits while a send confirmation is open, a T3
operation is running or a Dom update is under way, and tries again the next
day.

The update runs outside Dom, in its own systemd user unit (`dom-t3-update`), so
restarting Dom does not cut it short and two updates can't run at once. Dom
reads its progress from `t3-update.json` in the Dom home. If the update is
interrupted (a reboot, a crash), the next Dom start finishes the rollback from
that file and reports it. While it runs, T3 requests report that the bridge is
updating, Reconnect is refused, and a Dom `/update` waits.

An update goes in this order:

1. Check there is room for it (twice the size of `~/.t3-dom`, less `runtime/`,
   plus 256 MiB) and that no link in the state leaves that folder.
2. Install `t3@<new>` beside the old version under `~/.local/t3/<new>`, with
   `--before` set to a date at least 7 days ago so its dependencies settle
   too, and with only `PATH`, `HOME` and the locale in npm's environment. T3
   Code's package has no install scripts and no dependencies, so
   `--ignore-scripts` costs nothing; `[t3] ignore_scripts = false` lets scripts
   run.
3. Stop `t3.service` and tar `~/.t3-dom` (without `runtime/`) into
   `~/.local/share/dom/t3-backups/` (mode 700, `t3-state-<old>-<time>.tar.gz`).
   This is not the Dom home's `backups` folder, which is copied off the machine,
   because the state holds sign-ins. A newer T3 Code migrates its state, and an
   older one may not read it back.
4. Set `[t3] version`, rewrite the unit and start it.
5. Wait up to 5 minutes for `http://127.0.0.1:<port>/` to answer 200 with no
   restart of the unit. A new version's first start stages its runtime under
   `~/.t3-dom/runtime/versions/`, which took about 2.5 minutes on a Pi.
6. Make one read-only call the way `/t3` does, to confirm Dom can still talk to
   it. This needs the sign-in from `dom t3-connect` and a reachable machine;
   without them only the machine list is checked.

If any step after the install fails, Dom undoes the steps that ran, each on its
own so one failure doesn't stop the rest: the state is restored from the backup
(keeping the existing `runtime/`), `[t3] version` and the old unit are put
back, and the old service is started and checked, whatever else went wrong.
Either way you get one line in your DM, and Dom sees it too. A success is
silent: "T3 Code bridge updated 0.1.10 → 0.1.14". A release that fails its health
check or the read is marked as bad and not tried again; a failure before that
(npm, disk space, the backup) is tried again the next day, three times at most.

Afterwards Dom keeps the previous version's folder and staged runtime, and the
last two state backups, and removes older ones. The failed version's leftovers
go too.

To update by hand, use the same steps, run in your terminal. It previews unless
you add `--yes`, and `--version` names a release (default: the newest one at
least 7 days old, in any minor). Dom picks up the new version at his next
nightly check or restart.

A hand run keeps the service stopped for part of the time, so run it where a
dropped connection can't kill it: in `tmux` or `screen`, or as
`systemd-run --user --unit=dom-t3-update --collect <python> -m dom t3-update
<home> --yes`. If Ctrl-C, a hangup or a terminate signal reaches it, it rolls
back before it exits. If it is killed outright, the next `dom t3-update` (or
Dom's next start or nightly check) finishes the rollback from the journal, and
Dom treats the bridge as busy until then.

```sh
dom t3-update path/to/dom-home
dom t3-update path/to/dom-home --version 0.1.14 --yes
```

## Link or unlink a machine

A headless server starts with linked environments switched off. Turn the Labs
switch on before linking: with `t3.service` stopped, write
`{"linkedEnvironmentsEnabled": true}` to `~/.t3-dom/userdata/settings.json`, then
start the service again. Linking needs a single-use pairing code from the other
machine; keep its scopes narrow:

```sh
# on the other machine
t3 pair --scope orchestration:read --scope orchestration:operate --ttl 10m --label "Dom"
```

Run the link command on the Pi as the service user, using the other machine's
T3 Connect address. Approve the request on that machine in T3 Code under
**Settings → Sharing & access**. Use `approval-required` (Supervised) so Dom can
pass on messages you confirm, or `read-only` if you only want Dom to read.

```sh
t3_dom environment link --base-dir "$HOME/.t3-dom" --access approval-required --pairing-code '<code>' '<environment-url>'
t3_dom environment list --base-dir "$HOME/.t3-dom" --json
```

To remove a link, also revoke it under **Authorized clients** on the
other machine so its session ends.

```sh
t3_dom environment unlink --base-dir "$HOME/.t3-dom" '<environment-id>'
```

## CLI compatibility

T3 Code v0.1.10 exposes the following commands. Each supported command
accepts `--base-dir DIR` to select a local T3 Code instance.

| Operation | Command and result |
| --- | --- |
| List links | `t3 environment list --json` returns an array with environment IDs, labels, access and reachability status. |
| List projects | `t3 project list --json` is rejected. The `project` group contains `add`, `remove` and `rename`. |
| List threads | `t3 thread list --project PROJECT --json` returns an array for a local project, ordered newest first. `PROJECT` is an ID or workspace path. Any display limit would be applied in Dom. |
| Read a thread | `t3 thread show THREAD --json --messages N` returns a `thread` object and a `messages` array. |
| Send to a thread | `t3 thread send --json THREAD -` takes text on stdin. This syntax is from CLI help. |

Links report remote reachability. Thread commands use the local server and
reject remote selectors such as `--environment` and `--environment-id`.
The CLI has no project discovery and cannot select a linked machine, so the
owner-DM bridge does both through T3 Code's MCP interface instead. T3 Code documents a
separate [MCP interface for outside agents](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/outside-agents.md).

## Sign in

Run `dom t3-connect <home>` to preview sign-in. Add `--yes` to register Dom with
the local gateway and authorize it using Supervised access. The command
stores the sign-in in `<home>/t3-token.json` with mode 0600. Sign-in lasts
30 days. Set `[t3] base_url` to the matching loopback origin if you changed
the service port.

## Use the bridge from Telegram

Enable `[t3] enabled` and restart Dom. In the owner's private chat, ask Dom
to summarize coding work, search for a thread, or read its latest messages.
Use a machine or thread ID if more than one matches a name. Dom sends one DM
note after a turn that accessed T3. Thread content is treated as untrusted
and shortened before reaching the model.

When you ask Dom to pass on a message, review the thread, machine, and exact
text in the confirmation. Tap **Send** to submit it in queue mode or
**Cancel** to discard it. The button expires after 10 minutes and can be
used once. Dom reports the result in the DM.

Use `/t3` to see the bridge status, sign-in expiry, reachable machines, and
the latest 15 audit entries. Dom keeps 180 days of audit history, including
failed operations and the exact text of staged and submitted messages.
Tap **Reconnect** to renew Supervised access. Dom sends one expiry reminder
per sign-in when three days or fewer remain.
