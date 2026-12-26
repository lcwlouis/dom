# Update and roll back

Use this guide when Dom runs as a [Raspberry Pi service](raspberry-pi.md) with a stable app symlink.

## Update to a new release

`dom deploy` does the whole update. In Telegram, `/update` (owner DM only) runs
the same command for you: it shows the newest release newer than the running
one, with its changelog section, and deploys it when you press the button.
Releases come from `[update] repo_url` (the public repository by default). Only
tags that are exactly `vX.Y.Z` are offered or deployed, never branches, other
refs or pre-release tags.

`/update` refuses to start, and keeps the offer for another tap, in the same
cases as the dashboard's **Restart**: while a desktop task runs or waits at a
log-in, approval or "Keep going?" card, or a model switch or T3 Code send card
waits for you. They live in memory and would be lost when the update stops Dom.
From the tap until the update is over, no new desktop task or card starts. A
second `/update` while one is running says so and changes nothing.

```sh
root=~/dom
cd "$root/app"
.venv/bin/python -m dom deploy "$root/instance" vX.Y.Z
```

The steps, in order:

1. Check the repository's current tag list. An up-to-date check downloads no release files.
   Dom fetches the chosen tag into `~/dom/repo.git` without its history and reuses a cached copy
   only when the remote still advertises the same object. For `/update` the commit must also
   match the one you were shown. Existing caches and rollback folders stay in place.
2. Unpack the tag into `releases/vX.Y.Z` with `git archive`, skipping the dashboard test
   screenshots in `web/screens/baseline`. Check that it
   has the built dashboard (`dom/web/static/app/index.html`), and run
   `uv sync --frozen --no-dev` there. Dom keeps running meanwhile. If this
   fails, nothing else changes. Then compile the new release's Python files at
   low priority, so its first start does not have to; if that fails or takes
   more than five minutes, the update carries on. Tags before v0.8.2 have no built dashboard, so
   `dom deploy` refuses them.
3. Stop `dom.service` and back up the instance home into `backups/pre-update/`
   (the latest three are kept there, apart from the nightly archives). If the
   backup fails, the current release starts again and the update stops.
4. Repoint `app` to the new release (a new symlink renamed over the old one)
   and start `dom.service`.
5. Wait up to 120 seconds (`--health-seconds`) for the new process to report
   ready and stay up for 10 seconds. On success, delete every release folder
   except the new one and the previous one.
6. Otherwise repoint `app` to the previous release and start it again. If that
   also fails, Dom messages you through the Bot API directly.

If the deploy itself dies part-way (out of memory, or `systemctl --user stop
dom-update`), the `dom-update` unit then runs `dom deploy <home> --recover`. A
new release that is already running and stays up for 10 seconds is kept.
Otherwise the previous release starts again, and you get the outcome in
Telegram as usual. If the machine goes down or reboots during an update, the
recovery leaves it alone, and Dom says at his next start how far it got. After a `dom deploy` you ran by hand was interrupted,
run `.venv/bin/python -m dom deploy "$root/instance" --recover` from `$root/app`
yourself.

The outcome is saved in the instance home (`update-state.json`) and the Dom
process that comes up sends it to you in Telegram. After a successful update,
that installed release's changelog section is also recorded once as an event in
the owner DM history, where Dom reads it on the next turn: every bullet's bold
lead with its first sentence (so a long release is never cut halfway), and a
last line pointing Dom to the full section through the `own_code` tool. Failed
updates do not record release notes. `uv` is looked up on `PATH` and then in
`~/.local/bin`. Only one deploy runs at a time.

`/update` runs the deploy in a transient user unit named `dom-update`, so it
keeps running while `dom.service` restarts. Read its log with
`journalctl --user -u dom-update`. The first `/update` needs a release that
already has the command, so deploy that one with `dom deploy` by hand.

### Roll back by hand

To go back to the previous release, stop Dom, make the config readable by that
release, then repoint `app`, using the folder name `dom deploy` reported as kept.

Before returning to a release without group mail requests, reject or cancel any open group mail
previews and let active sends finish. Older releases cannot check these permissions. Remove
`owner_group_mail` from `config.toml` if you saved it. A restart invalidates outstanding permissions
on versions that support this feature.

From v0.8.3 the dashboard can save any reasoning effort a provider lists, such as
`high`. v0.8.2 and older accept only `low` and `medium`, and refuse to start with
any other `reasoning_effort` in `config.toml`. So when rolling back past v0.8.3,
check the config **before** starting the old release. The same goes for
`[between_chats] follow_ups = "on"`: releases from before follow-ups could be on
accept only `off` and `shadow`. (Older releases ignore
`[providers.<name>]` tables, so those can stay.)

```sh
root=~/dom
systemctl --user stop dom.service
home="$root/instance"
grep -n 'reasoning_effort' "$home/config.toml"
# Every reasoning_effort line must say "low" or "medium". Edit any other value to one of those,
# or delete the line. (config.toml.bak is the file before the most recent dashboard save and
# config.toml.orig the file before the first; either may already hold a newer effort, so check
# whichever you restore with the same grep.)
grep -n 'follow_ups' "$home/config.toml"
# If it says follow_ups = "on" and the release you roll back to is older than the one that added "on",
# change it to "shadow" (that release refuses to start with "on"). Dom is stopped, so edit the file.
# Better, before stopping him: set Settings > What Dom may do > Follow-ups to shadow and wait a minute,
# so what he was about to ask is settled as not sent.
ln -s "releases/<previous>" "$root/app.next"
mv -Tf "$root/app.next" "$root/app"
systemctl --user start dom.service
```

Rollbacks rely on every migration staying readable and writable by the previous
release: add tables, columns and indexes, or rebuild a table with the same columns
(for example to widen a `CHECK`), but never remove or rename anything the previous
release uses. The previous release skips versions it does not know and runs on the
migrated database. A release that breaks this rule must say so in its changelog,
and is rolled back by restore.

If the newer code migrated the database to an incompatible version, move the
current instance home aside and use the old release's
`dom restore <archive> <home>` to restore the pre-update archive (in
`backups/pre-update/`, named in the update's report) before starting
the old service. Preserve the moved home for recovery of data written after the
update. Keep the bot stopped during the restore.

### Before going back to a release without group email previews

Reject pending email previews and cancel any email facts still waiting to go out. Wait for any send already in
progress to settle. Older releases cannot check the original group, topic and request again before sending.
Finish or reject pending approvals that depend on an edited message before downgrading. Older releases do not track
request edits separately from background changes to a photo or file.

### Rolling back past questions to a friend

The `questions` table (migration 0087) only adds, so an older release runs on the migrated database. That release
does not know about it: it would send a question still waiting to go without its buttons, ignore taps on buttons
already sent, and never report a deadline. Before rolling back, ask Dom what he carries between chats,
which lists the questions waiting, and tell him to stop waiting on each. Upgrading again picks up what is left, and
reports a passed deadline once.

The migration also adds a trigger on `chats` that marks a friend's questions revoked when their chat is closed to Dom.
It stays active on an older release and changes only the `questions` table, so a chat closed while rolled back stays
closed to those questions after upgrading.
