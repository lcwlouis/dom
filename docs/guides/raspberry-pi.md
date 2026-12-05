# Deploy Dom on a Raspberry Pi

Use a 64-bit Raspberry Pi OS installation. Run Dom under your regular account.
Keep its instance home separate from the code so releases can be switched without
moving the database, notes or secrets.

```text
~/dom/
  app -> releases/<tag>
  releases/<tag>/
  repo.git/        cache of the release tags (created by dom deploy)
  instance/
  backups/
```

Studio cloud backups (voice and round video notes) encode media with `ffmpeg`, and Dom cuts the incoming videos into frame strips (see [Media Dom sees and sends](../concepts/privacy.md#media-dom-sees-and-sends)). Install it once with
`sudo apt install ffmpeg`; check with `ffmpeg -hide_banner -encoders | grep -E 'libopus|libx264| aac'`. Dom uses the
`ffmpeg` on `PATH`; no other tool is needed (the strips' time labels are drawn with Pillow, which Dom already installs).

Run Python from `~/dom/app`. When you run `python -m dom` from your user home,
the `~/dom` folder can shadow the installed `dom` package. Use a normal `cd` into
the `app` symlink so the installer records the stable app path.

Maintainers [cut releases from tags](../../CONTRIBUTING.md#cut-a-release). See [updates and rollback](update-and-roll-back.md) and [backups](back-up-and-restore.md).

## Stage the first release

Clone into a separate directory, such as `~/dom-source`, because `~/dom` holds the installed service.
Choose a release tag and replace `vX.Y.Z` below. Use [the update guide](update-and-roll-back.md) for subsequent releases.

```sh
git clone https://github.com/lcwlouis/dom.git ~/dom-source
cd ~/dom-source
root=~/dom
tag=vX.Y.Z
release="$root/releases/$tag"
mkdir -p "$root/releases"
mkdir "$release"
git archive "$tag" | tar -x -C "$release"
(cd "$release" && uv sync --frozen --no-dev)
```

Use a new release directory each time. If staging fails, leave `app` pointing
at the current release until the new one is ready.

## Install on first run

```sh
ln -s "releases/$tag" "$root/app"
cd "$root/app"
.venv/bin/python -m dom init "$root/instance"
```

Copy `$root/instance/.env.example` to `$root/instance/.env` and set its mode to `600`. Set the keys as
described in the [quick start](../getting-started/quick-start.md#add-keys-and-a-personality). Then check the
home, preview the units and install them.

```sh
.venv/bin/python -m dom doctor "$root/instance"
.venv/bin/python -m dom install-service "$root/instance"
.venv/bin/python -m dom install-service "$root/instance" --yes
```

The installer writes three user units to `~/.config/systemd/user/`, reloads
systemd and enables and starts the bot and backup timer. It refuses to replace
customized unit files without `--force`. Run the printed `loginctl enable-linger`
command if linger is off, using an account authorized to enable it. Linger lets
the user service start at boot and continue after logout. Once the service starts, follow
[Claim Dom and say hi](../getting-started/quick-start.md#claim-dom-and-say-hi).

The bot service uses `MemoryHigh=500M`, `MemoryMax=700M`, `Restart=on-failure`,
`RestartSec=15` and `Nice=5`. The dashboard's Restart button relies on `Restart=on-failure`: Dom stops gracefully
and `dom run` exits with code 75, which systemd treats as a failure and restarts after `RestartSec`. On macOS, a
launchd agent restarts it the same way with `KeepAlive` set to `{ SuccessfulExit = false; }`. Run by hand,
`dom run` simply stops. The persistent timer runs the backup at 04:00 in the
Pi's local time, with idle I/O scheduling. The backup command keeps the latest
seven archives in `~/dom/backups`. Archives include `.env` and private data, and the owner's place photos (`media/places/`); the rest of `media/` is left out, since Telegram keeps those files.

## Shutdown and start notices

When Dom is asked to stop, he sends one system notice to your private chat before he exits, such as
`⏻ Dom is shutting down (stopped)`. The reason is `restarting` for the dashboard's Restart, `updating to vX.Y.Z` while
`/update` or `dom deploy` stops the service, and `stopped` otherwise: `systemctl restart` and a plain stop send Dom the
same signal. The send gets three seconds, so an unreachable Telegram doesn't hold up the shutdown.

A start is quiet after a requested stop on the same version. Dom says `⏻ Dom is back after an unexpected stop` after a
crash, a kill or a power cut, and `⏻ Dom is back on vX.Y.Z` when another version ran last. To turn all of these off, set
`lifecycle_notices = false` at the top of `config.toml` and restart.

## Keep logs across reboots

Raspberry Pi OS ships
`/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf` with
`Storage=volatile`. As an administrator, create
`/etc/systemd/journald.conf.d/99-dom-persistent.conf` so it sorts later.

```ini
[Journal]
Storage=persistent
```

Restart `systemd-journald.service` as an administrator to apply the change.
Query the service and timer logs from the Dom account.

```sh
journalctl --user -u dom.service -f
journalctl --user -u dom-backup.service --since yesterday
journalctl --user -b -1 -u dom.service
systemctl --user list-timers dom-backup.timer
```

## Log power, temperature and free memory

A one-minute sample can help diagnose under-voltage or memory pressure. Verify
your user can run `vcgencmd get_throttled` and `vcgencmd measure_temp`. Save these
units under `~/.config/systemd/user/`.

`pi-health.service`

```ini
[Unit]
Description=Log Raspberry Pi power, temperature and memory

[Service]
Type=oneshot
ExecStart=/usr/bin/vcgencmd get_throttled
ExecStart=/usr/bin/vcgencmd measure_temp
ExecStart=/usr/bin/free -m
```

`pi-health.timer`

```ini
[Unit]
Description=Sample Raspberry Pi health once a minute

[Timer]
OnCalendar=*-*-* *:*:00
AccuracySec=1s

[Install]
WantedBy=timers.target
```

Run `systemctl --user daemon-reload` and
`systemctl --user enable --now pi-health.timer`. Read the samples with
`journalctl --user -u pi-health.service`.

## Optional desktop

The desktop image is about 8.4 GB. Give the Pi enough disk space for the download
and unpacked layers. Pull it by itself in a detached terminal such as a
`tmux` session. Wait for it to finish before building a release or starting
other heavy work. See [Desktop network](desktop.md) for the firewall and
isolation checks.
