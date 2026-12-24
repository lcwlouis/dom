# Deploy Dom on a Raspberry Pi

Use a 64-bit Raspberry Pi OS installation. Run Dom under your regular account.
Keep its instance home separate from the code so releases can be switched without
moving the database, notes or secrets.

```text
~/dom/
  app -> releases/<tag>
  releases/<tag>/
  repo.git/        cache of downloaded releases
  instance/
  backups/
```

Studio cloud backups (voice and round video notes) encode media with `ffmpeg`, and Dom cuts the incoming videos into frame strips (see [Media Dom sees and sends](../concepts/privacy.md#media-dom-sees-and-sends)). Install it once with
`sudo apt install ffmpeg`; check with `ffmpeg -hide_banner -encoders | grep -E 'libopus|libx264| aac'`. Dom uses the
`ffmpeg` on `PATH`; no other tool is needed for those (the strips' time labels are drawn with Pillow, which Dom already installs).

To let Dom download TikToks and uncaptioned videos from [links](video-links.md) and read their comments, also install
`yt-dlp` and Deno for the account that runs Dom. Neither is a Python dependency of Dom, so releases don't pin them and
you can update them on their own:

```sh
uv tool install "yt-dlp[default]"                      # later: uv tool upgrade yt-dlp
curl -fsSL https://deno.land/install.sh | sh           # installs to ~/.deno/bin; needs unzip
~/.local/bin/yt-dlp --version && ~/.deno/bin/deno --version
```

Without them Dom still reads titles and YouTube captions. They run inside the bot service; see
[Memory used by downloads](#memory-used-by-downloads).

Run Python from `~/dom/app`. When you run `python -m dom` from your user home,
the `~/dom` folder can shadow the installed `dom` package. Use a normal `cd` into
the `app` symlink so the installer records the stable app path.

Maintainers [cut releases from tags](../../CONTRIBUTING.md#cut-a-release). See [updates and rollback](update-and-roll-back.md) and [backups](back-up-and-restore.md).

## Stage the first release

Choose a release tag and replace `vX.Y.Z` below. Each release includes its built dashboard, so the Pi never
needs Node. Download just that tag into the cache Dom uses for [later updates](update-and-roll-back.md).
The archive skips the dashboard test screenshots.

```sh
root=~/dom
tag=vX.Y.Z
release="$root/releases/$tag"
mkdir -p "$root/releases"
mkdir "$release"
(
    set -eo pipefail
    git init --bare --quiet "$root/repo.git"
    cd "$root/repo.git"
    git fetch --depth=1 --no-tags https://github.com/lcwlouis/dom.git "refs/tags/$tag:refs/tags/$tag"
    git archive "$tag" -- . ':(exclude)web/screens/baseline' | tar -x -C "$release"
    cd "$release"
    test -f dom/web/static/app/index.html
    uv sync --frozen --no-dev
)
```

Use a new release directory each time. If staging fails, leave `app` pointing
at the current release until the new one is ready.

## Set up Dom on the Pi

After you stage the release, link it and run setup from `~/dom/app`:

```sh
ln -s "releases/$tag" "$root/app"
cd "$root/app"
```

Pick one way in. Both end with a running service, then `/claim` in Telegram.

**In the SSH terminal.** `.venv/bin/python -m dom setup ~/dom/instance` creates the home, asks for your keys with hidden
input, checks each one and, on Linux with a user systemd, offers to install and start the service and the backup timer.
Then it waits for your `/claim`. Later, `.venv/bin/python -m dom setup ~/dom/instance <module>` changes one part
([Quick start](../getting-started/quick-start.md#change-a-part-later)).

**In a browser, over an SSH forward.** Install the service first. With no owner and no keys yet, the service starts in
setup mode, a web page on the Pi's own loopback:

```sh
.venv/bin/python -m dom init ~/dom/instance
.venv/bin/python -m dom install-service ~/dom/instance --yes
.venv/bin/python -m dom dashboard-link ~/dom/instance
```

Run the `ssh -L ...` line that `dashboard-link` prints on your own computer, then open the printed link in that
computer's browser. It works once and lasts 10 minutes; run `dashboard-link` again for a new one. When the required
steps pass, **Start Dom** hands over to the normal dashboard on the same port if the Dashboard step is **This machine
only** and you kept the port. Without a forward, `--lan` offers the
page over HTTPS on one private or Tailscale address for 30 minutes
(`.venv/bin/python -m dom setup ~/dom/instance --web --lan`, from an SSH terminal). See
[Setup mode](troubleshooting.md#setup-mode) for the certificate warning.

## Install on first run

By hand, from `$root/app` (linked above), instead of the wizard:

```sh
.venv/bin/python -m dom init "$root/instance"
```

Copy `$root/instance/.env.example` to `$root/instance/.env` and set its mode to `600`. Set the keys as
described in the [quick start](../getting-started/quick-start.md#set-up-by-hand). Then check the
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

The bot service uses `MemoryHigh=500M`, `MemoryMax=700M`, `OOMPolicy=continue`,
`Restart=on-failure`, `RestartSec=15` and `Nice=5`. The dashboard's Restart button relies on `Restart=on-failure`:
Dom stops gracefully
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

## Memory used by downloads

`yt-dlp`, Deno and `ffmpeg` run inside the bot service, so their memory counts toward its `MemoryHigh` and
`MemoryMax` (see [Install on first run](#install-on-first-run)). Two settings make a download that runs out of memory
cost the download and not Dom:

- On Linux, Dom starts `yt-dlp` and `ffmpeg` with `oom_score_adj` at 1000, which what they start (Deno included)
  inherits. At `MemoryMax` the kernel kills one of them before it kills Dom.
- The service has `OOMPolicy=continue`. Without it systemd stops the whole service when anything in it is killed for
  memory.

A service installed before `OOMPolicy=continue` was added needs it once: run `systemctl --user edit dom.service`, add
the two lines below, then `systemctl --user restart dom.service`. Check with
`systemctl --user show dom.service -p OOMPolicy`; `dom doctor` also warns when it isn't `continue`.

```ini
[Service]
OOMPolicy=continue
```

They still share the one limit, so a download that takes the service past `MemoryHigh` slows Dom down while it lasts.

### Measure one YouTube download

Do this once on your Pi, and again after a big `yt-dlp` or Deno update. Put a YouTube video of three minutes or more
in `url`. The command downloads its first three minutes the way Dom picks formats, in its own scope, and prints the
most memory that scope held (files under a `/tmp` kept in RAM are included):

```sh
url='https://www.youtube.com/watch?v=VIDEO_ID'
folder=$(mktemp -d)
PATH="$HOME/.deno/bin:$PATH" systemd-run --user --scope --quiet sh -c '
  "$HOME/.local/bin/yt-dlp" --ignore-config --no-playlist --use-extractors youtube,tiktok \
    -f "b[height<=480]/bv*[height<=480]+ba/b/bv*+ba" -S res:360,+size,+br --merge-output-format mp4 \
    --max-filesize 25M --download-sections "*0-180" -o "$0/clip.%(ext)s" -- "$1" &&
  numfmt --to=iec < "/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.peak"' "$folder" "$url"
rm -rf "$folder"
```

Then measure the real thing. Restart the service, send Dom a TikTok (it is always downloaded) and wait for the reply:

```sh
group=/sys/fs/cgroup$(systemctl --user show dom.service -p ControlGroup --value)
numfmt --to=iec < "$group/memory.peak"
cat "$group/memory.events"
```

`memory.peak` should stay under `MemoryHigh` (500M). A rising `high` count in `memory.events` means Dom was
slowed down; `oom_kill` above zero means something was killed. In either case set `download = false` under
`[video_links]`, or lower `max_minutes`. If `memory.peak` is missing, check that
`cat /sys/fs/cgroup/cgroup.controllers` lists `memory`: without it the service's memory limits don't apply either.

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

## Page pictures for documents

With Docker installed and the dashboard on, Dom builds a small image on the Pi that draws the pages of documents for
the Files page. It is about 1 GB and takes about ten minutes the first time, in the background at low priority; it
waits while a desktop is running or less than 4 GB of disk is free. `dom build-page-images <home>` builds it right
away. After that a document takes about ten seconds, using up to 512 MB of memory while it does.

## Optional desktop

The desktop image is about 8.4 GB. Give the Pi enough disk space for the download
and unpacked layers. Pull it by itself in a detached terminal such as a
`tmux` session. Wait for it to finish before building a release or starting
other heavy work. See [Desktop network](desktop.md) for the firewall and
isolation checks.
