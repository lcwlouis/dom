# Back up and restore Dom

Use a backup to recover the home folder and SQLite state if you lose the host or need to undo an update.
From the app checkout you used to install Dom, run:

```sh
uv run dom backup ~/dom-home
```

For a Pi service, run `.venv/bin/python -m dom backup ~/dom/instance` from `~/dom/app`. The command prints
the archive path. The default destination is `backups/` next to the home folder, with the latest seven archives
kept. Change those defaults with `--to` and `--keep`. The archives Dom takes for himself before an update or a
`dom memory ... --apply` go in `backups/pre-update/` and `backups/pre-memory/`, which keep their latest three each,
so a day of updates never pushes your nightly archives out.

A backup contains a consistent SQLite snapshot and the home files, including `.env` and private notes. It includes
your place photos and skips other Telegram media and debug traces. It also skips what belonged to the running
process (an update in progress, its ready marker, log-in codes and lock files), so a restore never brings an old
update back as if it were still running. Keep archives private. If you want a browsable
copy of the notes, send `/export` in your DM. That ZIP omits secrets, chat transcripts and the database.
[Privacy and data storage](../concepts/privacy.md#search-and-export) lists what each copy contains.

## Schedule backups on a Pi

The [Pi service installer](raspberry-pi.md#install-on-first-run) enables `dom-backup.timer`. The persistent
timer runs at 04:00 in the Pi's local time. Check its next run and its logs as the Dom service user.

```sh
systemctl --user list-timers dom-backup.timer
journalctl --user -u dom-backup.service --since yesterday
```

## Restore a backup

Stop Dom. Move the current home aside if it still exists, then run `uv run dom restore <archive> <home>` with
the archive and the empty destination you want Dom to use. Run `dom doctor` against the restored home before
starting Dom again. When reverting a release, use the app version that can read the archived database.
See [Update and roll back](update-and-roll-back.md#roll-back-by-hand).

## Rotate the encryption key

Use **Settings → Access** to rotate the encryption key while Dom is running. For offline maintenance, stop Dom
and run `dom rotate-key <home>` from the app environment. This replaces `DOM_MASTER_KEY` and re-encrypts the
stored secrets. Keep each retained archive together with the key material it was backed up with.
See [Security](../concepts/security.md#secrets-and-backups).
