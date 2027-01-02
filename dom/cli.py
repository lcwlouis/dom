"""The Dom command line."""

from __future__ import annotations

import dom.lazy_telegram  # noqa: F401  # first: before anything imports aiogram

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import socket
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher

from dom import doctor, habits, journal_archive, lifecycle, reflection, release, selftest, service, tracer
from dom.backup import backup, backup_before, restore
from dom._version import VERSION
from dom.claim import write_claim_code
from dom.config import Config, load_config
from dom.onboarding import terminal as onboarding_terminal
from dom.onboarding.engine import SetupError
from dom.onboarding.modules import CLI_MODULES
from dom.onboarding.steps.credentials import prepare_home
from dom.onboarding.steps.studio import STUDIO_PATHS
from dom.desktop import network as desktop_network
from dom.embedding import routed_embedding_client
from dom.home import Home, init_home
from dom.gifs import GifSearch
from dom.reachability import check_reachability
from dom.studio.client import StudioClient
from dom.studio.cloud import CloudStudio
from dom.importer import import_v2
from dom.jev import decisions_client
from dom.knowledge import KnowledgeIndex
from dom.llm import FallbackClient, routed_client
from dom.media import MediaDescriber
from dom.memory import service as memory_service
from dom.memory_import import BATCH_SIZE, requeue_import
from dom.stt import stt_client
from dom.search import SearchRouter, routed_search_client
from dom.store import Store
from dom.store.store import OutdatedDatabase
from dom.t3 import auth as t3_auth, service as t3_service, update as t3_update
from dom.t3.client import T3Unavailable
from dom.telegram import executor, owner
from dom.telegram.handlers import App, build_router
from dom.packs import seed_local_pack
from dom.traits import seed_starter_presets
from dom.usage import UsageRecorder
from dom.web.app import serving
from dom.web import setup_mode
from dom.web.plugin_pages import serving_pages
from dom.web.auth import Auth
from dom.web.login import mint_code

SHUTDOWN_DRAIN_SECONDS = 10
# `dom run`'s exit code after the dashboard's Restart (EX_TEMPFAIL). Non-zero, so systemd's Restart=on-failure and
# launchd's KeepAlive SuccessfulExit=false both start Dom again.
RESTART_EXIT = 75
ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "my_chat_member", "message_reaction"]


def _running_bot_pid(home: Path) -> int | None:
    """Return the PID recorded in ``home/ready.json`` if that process is still alive, else None."""
    path = Path(home) / release.READY
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = data.get("pid") if isinstance(data, dict) else None
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    except OSError:
        return None
    return pid


def require_secret(config: Config, name: str) -> str:
    value = config.secret(name)
    if not value:
        raise SystemExit(f"{name} is not set. Put it in {config.home / '.env'} or the environment.")
    return value


def chat_client(
    config: Config, http: httpx.AsyncClient, usage: UsageRecorder | None = None,
) -> FallbackClient:
    return routed_client(config, "chat", http, usage)


def search_client(
    config: Config, http: httpx.AsyncClient, usage: UsageRecorder | None = None,
) -> SearchRouter | None:
    return routed_search_client(config, http, usage)


def gif_search(config: Config, http: httpx.AsyncClient) -> GifSearch | None:
    key = config.secret("KLIPY_API_KEY")
    return GifSearch(key, http) if key else None


REQUEUE_LABELS = {
    "there": "in a note by the word check", "partly": "partly in a note by the word check",
    "lost": "in no note by the word check", "staged": "already queued", "done": "placed or confirmed by an organize",
    "left_out": "left out (they state Dom's own abilities)",
}


def cmd_eval(args: argparse.Namespace) -> int:
    """`dom eval tone` and `dom eval pairs` (dom.eval_tone): read state.db read-only, with no bot and no settings."""
    from dom import eval_tone

    try:
        if args.eval_command == "tone":
            print(eval_tone.tone_report(args.home, days=args.days, chat=args.chat))
        else:
            count = eval_tone.write_pairs(args.home, args.out, days=args.days, count=args.count)
            print(f"Wrote {count} pairs to {args.out}. Open it in a browser; delete it when you are done.")
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"eval {args.eval_command} failed: {exc}")
        return 1
    return 0


def cmd_build_page_images(home: Path) -> int:
    """`dom build-page-images`: build the image that draws document pages now, instead of waiting for Dom to."""
    from dom.previews import FOLDER, image

    if not home.is_dir():
        print("build-page-images failed: that home does not exist.")
        return 1
    found = asyncio.run(image.build(home / FOLDER, force=True, show=True))
    print({
        "ready": "Ready. Documents on the Files page now show their pages.",
        "docker": "Docker isn't installed or isn't running here.",
        "busy": "It is already being built. Try again in a few minutes.",
        "desktop": "A desktop is running. Stop it first, then try again.",
        "disk": "There is too little free disk space. This needs 4 GB free while it is set up, and keeps about 1 GB.",
    }.get(found, "The build failed. See the output above."))
    return 0 if found == "ready" else 1


def cmd_memory_migrate(home: Path, *, apply: bool) -> int:
    """`dom memory migrate`: count where every note line would go in layered memory (counts only, never a fact). The
    dry run reads the notes and state.db read-only, at any schema version. --apply needs Dom stopped, backs up
    state.db, copies every note into `memory/_pre_redesign_backup/`, and moves the notes over once; the note files
    are left as they were. Dom also does this by himself on the first start with `[memory] layered = true`."""
    from dom.memory import migrate
    from dom.owner_time import owner_zone

    try:
        config = load_config(home)
    except (OSError, ValueError) as exc:
        print(f"memory migrate failed: {exc}")
        return 1
    if config.owner_id is None:
        print("memory migrate stopped: no owner yet (claim Dom first).")
        return 1
    today = datetime.now(owner_zone(config)).date()
    budget = config.memory.always_in_mind_tokens
    if not apply:
        try:
            result = migrate.dry_run(Path(home), config.owner_id, today=today, hot_budget=budget)
        except (OSError, sqlite3.Error) as exc:
            print(f"memory migrate failed: {exc}")
            return 1
        print(migrate.report(result))
        print("Dry run: nothing was changed. Run with --apply (Dom stopped) to move the notes over.")
        return 0
    if not config.memory.layered:
        print("memory migrate refused: set [memory] layered = true first, so nothing keeps writing to the notes alone.")
        return 1
    running_pid = _running_bot_pid(home)
    if running_pid is not None:
        print(f"memory migrate refused: Dom appears to be running (PID {running_pid} in {release.READY}). Stop Dom first.")
        return 1
    try:
        archive = backup_before(home, "pre-memory")
    except (OSError, EOFError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        print(f"memory migrate refused: could not back up state.db first: {exc}")
        return 1
    print(f"Backed up to {archive}")
    store = Store(home, config.owner_id)
    try:
        result = migrate.run(Path(home), store, config.owner_id, today=today, hot_budget=budget)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"memory migrate failed, nothing was moved: {exc}")
        return 1
    finally:
        store.close()
    if not result:
        print("Already moved to layered memory; nothing to do.")
        return 0
    print("\n".join(f"{migrate.REPORT_LABELS[key]}: {value}" for key, value in result.items() if key in migrate.REPORT_LABELS))
    print(f"Notes copied, untouched, to {result['backup']} and {result['private_backup']}. Start Dom to use them.")
    return 0


def cmd_requeue_import(home: Path, *, apply: bool) -> int:
    """`dom memory requeue-import`: count the approved imported facts by where they stand and, with --apply, queue
    every one that no organize placed or confirmed, so the organizer decides each again. It prints counts only, never
    a fact. The dry run opens state.db read-only and never migrates it (an older database stops it). --apply needs Dom
    stopped (the running organizer rewrites the same queue) and backs up state.db first."""
    if apply:
        running_pid = _running_bot_pid(home)
        if running_pid is not None:
            print(
                f"requeue-import refused: Dom appears to be running (PID {running_pid} in {release.READY}), and his "
                "organizer rewrites the same queue. Stop Dom first, then run this again."
            )
            return 1
        try:
            archive = backup_before(home, "pre-memory")
        except (OSError, EOFError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
            print(f"requeue-import refused: could not back up state.db first: {exc}")
            return 1
        print(f"Backed up to {archive}")
    try:
        config = load_config(home)
        store = Store(home, config.owner_id) if apply else Store.read_only(home, config.owner_id)
    except OutdatedDatabase as exc:
        print(
            f"requeue-import stopped: {exc}. The dry run only reads the database and never migrates it. Run it with "
            "--apply (with Dom stopped), which backs state.db up and migrates it first."
        )
        return 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"requeue-import failed: {exc}")
        return 1
    try:
        result = asyncio.run(requeue_import(
            store, Home(home), config.owner_id, config.timezone, apply=apply, at=datetime.now(timezone.utc).isoformat(),
        ))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"requeue-import failed: {exc}")
        return 1
    finally:
        store.close()

    def counts(classes: dict[str, int]) -> str:
        return ", ".join(f"{REQUEUE_LABELS[name]} {count}" for name, count in classes.items() if count) or "none"

    print(f"Approved imported facts: {result['total']} ({counts(result['classes'])})")
    for source, classes in result["sources"].items():
        print(f"  {source}: {counts(classes)}")
    classes = result["classes"]
    queueable = classes["there"] + classes["partly"] + classes["lost"]
    calls = -(-queueable // BATCH_SIZE)
    if apply:
        print(f"Queued {result['staged']} fact(s) again. Dom's organizer decides each one in his downtime, "
              f"{BATCH_SIZE} per model call (about {-(-result['staged'] // BATCH_SIZE)} calls, under the spend rules).")
    elif queueable:
        print(f"Dry run, nothing changed. The word check is only an estimate: --apply queues all {queueable} "
              f"and the organizer decides each one (about {calls} model calls in downtime).")
    else:
        print("Dry run, nothing changed. Nothing to queue.")
    return 0


def cmd_t3_update(home: Path, version: str | None, *, yes: bool) -> int:
    try:
        config = load_config(home).t3
        if t3_update.interrupted(home):  # a run that was cut short leaves the service stopped: settle it first
            if not yes:
                print("An earlier T3 Code update was interrupted. With --yes it is rolled back before anything else.")
            elif (recovered := t3_update.recover(home, config)) is not None:
                print(recovered.message)
                config = load_config(home).t3
        if version is None:
            version = t3_update.candidates(config)[1]
            if version is None:
                print(f"No T3 Code release newer than {config.version} has been out for 7 days. "
                      "Name one with --version.")
                return 0
        elif not t3_update.VERSION.fullmatch(version):
            print(f"t3-update failed: {version!r} is not a t3 version like 0.1.14.")
            return 1
    except (OSError, ValueError, t3_update.UpdateError) as exc:
        print(f"t3-update failed: {exc}")
        return 1
    if version == config.version:
        print(f"T3 Code is already at {version}.")
        return 0
    print(f"T3 Code {config.version} -> {version}: install it beside the old one, stop t3.service and back up "
          f"~/.t3-dom, set [t3] version, reinstall the unit, wait up to {t3_update.HEALTH_SECONDS // 60} minutes "
          "for the gateway, then roll back if anything fails.")
    if not yes:
        print("Dry run. Add --yes to update.")
        return 0
    outcome = t3_update.run(home, config, version, progress=print)
    print(outcome.message)
    return 0 if outcome.ok else 1


def cmd_init(home: Path, timezone: str | None = None) -> int:
    try:
        init_home(home, timezone)
    except FileExistsError as exc:
        print(f"Refusing to initialise: {exc}")
        return 1
    code = write_claim_code(home)
    print(
        f"Created {home} (timezone {load_config(home).timezone}; change it in config.toml)\n\n"
        "Next steps:\n"
        f"  1. Run guided setup:  dom setup {home}\n"
        f"     (Or copy {home / '.env.example'} to {home / '.env'}, fill in your tokens, and edit {home / 'SOUL.md'}.)\n"
        f"  2. Start the bot:  dom run {home}   (python -m dom run {home})\n"
        f"  3. In a private chat with your bot, send:  /claim {code}\n"
    )
    return 0


def cmd_import(old_workspace: Path, home: Path, owner_id: int) -> int:
    try:
        report = import_v2(old_workspace, home, owner_id)
    except (FileExistsError, ValueError) as exc:
        print(f"Import refused: {exc}")
        return 1
    print(f"Imported {len(report.imported)} files into {home}.")
    sections = (
        ("Handle-only profiles (numeric id unknown, they bind on the person's first message)", report.unresolved),
        ("Over their memory limit (copied as is; Dom will prune them)", report.over_limit),
        ("Skipped (unrecognised)", report.skipped),
        ("Kept for reference, not imported", report.legacy),
    )
    for title, items in sections:
        if items:
            print(f"\n{title}:")
            for item in items:
                print(f"  {item}")
    return 0


async def run(home: Path, *, carried_session: str | None = None) -> bool:
    """Run Dom until it stops; True when the owner asked for a restart from the dashboard. `carried_session` is a
    setup-mode login that stays signed in on the dashboard."""
    config = load_config(home)
    try:
        auth = Auth(config) if config.web.enabled else None
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if "chat" not in config.models:
        raise SystemExit(f"{home / 'config.toml'} needs a [models.chat] section.")
    bot = Bot(token=require_secret(config, "TELEGRAM_BOT_TOKEN"))
    store = Store(home, config.owner_id)
    app = None
    try:
        me = await bot.get_me()
        if repaired := await store.adopt_bot(me.id):
            logging.getLogger("dom").warning(
                "the Telegram bot changed (now @%s): read markers and memory cursors reset in %d chat(s)", me.username, repaired,
            )
        async with httpx.AsyncClient() as http, httpx.AsyncClient(trust_env=False) as studio_http:
            usage = UsageRecorder(store)
            client = chat_client(config, http, usage)
            jev = decisions_client(config, http, usage)
            media = routed_client(config, "media", http, usage)
            stt = stt_client(config, http, usage)
            studio = config.studio
            studio_token = config.secret(studio.token_env) if studio.enabled and studio.base_url else None
            app = App(
                config=config, home=Home(home), store=store, client=client,
                bot=bot, bot_username=me.username or "", jev=jev, bot_id=me.id, bot_topics=bool(getattr(me, "has_topics_enabled", False)),
                media_describer=MediaDescriber(media if media.available else None, bot, stt=stt),
                stt=stt,
                search_client=search_client(config, http, usage), gifs=gif_search(config, http),
                studio=StudioClient(studio, studio_token, studio_http) if studio_token else None,
                studio_http=studio_http,
                cloud_studio=CloudStudio(studio_http, usage),
                draft_client=routed_client(config, "drafting", http, usage),
                escalation_client=routed_client(config, "escalation", http, usage),
                embedding_client=routed_embedding_client(config, http, usage),
            )
            await app.stickers.refresh()
            if added := await seed_starter_presets(app.home, store):
                logging.getLogger("dom").info("added the starter presets: %s", ", ".join(added))
            if await seed_local_pack(app.home, store, config.world.country):
                logging.getLogger("dom").info("added the %s local pack as memory/LOCAL.md", config.world.country)
            from dom.deletion import recover_deletions
            await recover_deletions(app.home.root, app.store)
            # A note change a crash cut short (a line moving to the former file) is finished before anything reads it.
            if settled := await asyncio.to_thread(app.home.scoped(allow_private=True).settle_changes):
                logging.getLogger("dom").info("finished %d interrupted note change(s)", settled)
            await app.memory_doctor.share_dates()
            await memory_service.start(app)  # layered memory: the one-time move from notes, when switched on
            await app.plugins.cleanup_drafts()
            await app.desktop_permissions.expire_pending()
            await app.secret_requests.expire_pending()
            await app.booking.recover()
            if app.desktop_worker is not None:
                await app.desktop_worker.recover()
            app.dispatch.jobs.register("habits", habits.due, partial(habits.run, app))
            app.dispatch.jobs.register("reflection", reflection.due, partial(reflection.run, app))
            # Self-directed work is planned in the same nightly window, after the reflection (the daydream).
            app.dispatch.jobs.register("self-work", reflection.due, app.self_work.plan)
            # Noticings and goal progress run once nightly in the same reflection window (at most one small call).
            app.dispatch.jobs.register("noticings", reflection.due, app.noticings.reflect)
            app.dispatch.jobs.register("selftest", selftest.due, partial(selftest.run_night, app))  # while Dom sleeps, when it's quiet
            app.dispatch.jobs.register("memory-upkeep", journal_archive.due, partial(journal_archive.run, app))
            app.dispatch.jobs.register("guest-artifacts", journal_archive.due, app.guest_desktop.prune_artifacts)
            app.dispatch._spawn(app.knowledge.run_background())
            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(app))
            if config.owner_id is not None:
                await owner.refresh_menu(app)
            else:
                logging.getLogger("dom").warning(
                    "No owner yet: send /claim <code> to @%s (the code is in %s).", me.username, home / ".claim"
                )
            # Before the dashboard and the dispatcher read a level, and before mark_started moves the version on.
            ask_first = await lifecycle.reset_ask_first(app)
            # aiogram stops on SIGINT/SIGTERM; it waits a bounded time for running handlers.
            async with serving(app, auth, carried_session=carried_session), serving_pages(app):
                try:
                    await app.media_files.reconcile()  # before anything new is saved
                except Exception:
                    logging.getLogger("dom").warning("could not reconcile the kept media", exc_info=True)
                try:
                    app.traces = tracer.open_writer(home, lambda: app.config)
                    app.traces.start()
                except Exception:  # the tracer is a debugging aid: Dom runs without it rather than not at all
                    logging.getLogger("dom").warning("could not open the trace store; turns are not traced", exc_info=True)
                    app.traces = None
                if app.traces is not None:
                    try:  # a forget that could not delete its traces left them for now
                        await tracer.apply_pending_forget(app.traces, home)
                        await app.traces.prune()
                    except Exception:
                        logging.getLogger("dom").warning("could not tidy the trace store at start", exc_info=True)
                app.dispatch.start()
                await app.noticings.recover()  # accepted cards a stopped process left unfinished, with everything up
                app.dispatch._spawn(check_reachability(app))
                if app.cloud_studio is not None:
                    await app.cloud_studio.reconcile_pending(config)
                try:
                    release.mark_ready(home)  # a deploy in progress waits for this before it keeps the release
                except OSError:
                    logging.getLogger("dom").warning("could not write the ready marker for deploys")
                try:  # a deploy left pending by a machine that went down with it: report how it ended
                    release.settle(release.Layout.installed(), home, VERSION)
                except release.DeployError:
                    pass  # not run from a release folder, so no deploy runs here
                except OSError:
                    logging.getLogger("dom").warning("could not check for an interrupted update", exc_info=True)
                owner.watch_update(app)
                app.page_previews.start(eager=config.web.enabled)
                if app.t3 is not None:
                    app.t3.watch()
                if notice := await lifecycle.mark_started(app, ask_first_settled=ask_first.settled):
                    app.dispatch._spawn(lifecycle.announce(app, notice))
                if ask_first.notice:  # it changed what Dom may do: told even with lifecycle notices off
                    app.dispatch._spawn(lifecycle.announce(app, ask_first.notice, always=True))
                try:
                    await dispatcher.start_polling(
                        bot, allowed_updates=ALLOWED_UPDATES,
                        tasks_shutdown_timeout=SHUTDOWN_DRAIN_SECONDS, close_bot_session=False,
                    )
                    # Polling returns only for a requested stop (SIGTERM, SIGINT); a crash raises past this. Said
                    # before the slower teardown below, which a service manager's stop timeout could cut off.
                    await lifecycle.stopping(app)
                finally:
                    if app.cloud_studio is not None:
                        await app.cloud_studio.aclose()
                    await app.page_previews.close()
                    await app.self_work.close()
                    if app.desktop_worker is not None:
                        await app.desktop_worker.close()
                    await app.dispatch.close()
                    await app.google.close()
                    if app.traces is not None:
                        await app.traces.close()
                        app.traces.store.close()
    finally:
        if app is not None and app.desktop_worker is not None:
            await app.desktop_worker.close()
        await executor.cancel_pending_deletions()
        store.close()
        await bot.session.close()
    return app is not None and app.restart_requested


def _log_to_stderr() -> None:
    """The logging of a running bot."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would put the KLIPY key in the log
    # Its line for every update would show that a friend tapped something, when they chose "Don't pass anything on".
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


async def _run_logged(home: Path) -> bool:
    """`dom setup`'s "run Dom in this terminal": `dom run`, logging included. The wizard itself stays quiet."""
    _log_to_stderr()
    return await run(home)


async def start(home: Path, *, web: bool = False, lan: str | None = None) -> bool:
    """`dom run`: in setup mode first when the home is brand new (or `dom setup --web` asks), then Dom itself in the
    same process. True when Dom should be restarted."""
    carried = None
    if web or setup_mode.needs_setup(home):
        handover = await setup_mode.run(
            home, running_pid=_running_bot_pid, tty=sys.stdin.isatty() and sys.stdout.isatty(), lan=lan,
        )
        if handover is None:
            return False
        carried = handover.carried_session
    return await run(home, carried_session=carried)


def cmd_setup_web(home: Path, lan: str | None) -> int:
    """`dom setup <home> --web`: set up in the browser, then run Dom here."""
    home = home.resolve()
    _log_to_stderr()
    try:
        prepare_home(home)
        return RESTART_EXIT if asyncio.run(start(home, web=True, lan=lan)) else 0
    except SetupError as exc:
        print(f"Setup stopped: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nSetup interrupted. Run dom setup --web again to continue.")
        return 130


def cmd_dashboard_link(home: Path) -> int:
    """A fresh one-time sign-in link for the dashboard on this machine (setup mode or a token-only dashboard)."""
    try:
        config = load_config(home)
    except (OSError, ValueError) as exc:
        print(f"dashboard-link failed: {exc}")
        return 1
    if origin := setup_mode.listening(home):  # setup mode is running: its own address, whatever the config says
        port = int(origin.rpartition(":")[2])
    elif config.web.enabled and (config.web.access_team or not config.web.dev_token_env):
        print("This dashboard is protected by Cloudflare Access: sign in through its address instead.")
        return 1
    elif not config.web.enabled and not setup_mode.needs_setup(home):
        print(f"The dashboard is off. Turn it on with: dom setup {home} dashboard")
        return 1
    else:
        port = setup_mode.setup_port(home) if not config.web.enabled else config.web.port
        origin = f"http://127.0.0.1:{port}"
    print(f"{origin}/app/login#c={mint_code(home)}")
    print("This link works once and expires in 10 minutes. Open it in a browser on this machine.")
    if os.environ.get("SSH_CONNECTION") and origin.startswith("http://127.0.0.1"):
        host = socket.gethostname()
        user = os.environ.get("USER", "<user>")
        print(f"From your own computer, forward the port first:  ssh -L {port}:127.0.0.1:{port} {user}@{host or '<this-machine>'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dom")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("init", "create a new home folder"), ("run", "run the bot")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("home", type=Path)
        if name == "init":
            p.add_argument("--timezone", help="IANA timezone, e.g. Asia/Singapore (default: this machine's)")
    setup_wizard = sub.add_parser("setup", help="guide initial setup or configure a module")
    setup_wizard.add_argument("home", type=Path)
    setup_wizard.add_argument("module", nargs="?", choices=CLI_MODULES, help="configure one module only")
    setup_wizard.add_argument("--offline", action="store_true", help="skip live probes and save values untested")
    setup_wizard.add_argument("--new-claim-code", action="store_true", help="replace the claim code while unclaimed")
    setup_wizard.add_argument("--web", action="store_true", help="set up in your browser (setup mode), then start Dom here")
    setup_wizard.add_argument(
        "--lan", dest="network_address", nargs="?", const="auto", metavar="ADDRESS",
        help="with --web: serve setup over HTTPS on one private or Tailscale address of this machine, for 30 minutes",
    )
    setup_wizard.add_argument("--studio", choices=STUDIO_PATHS, help="skip the studio path question: local, cloud or apis")
    setup_wizard.add_argument("--studio-url", default="", help="the studio's address, for local or cloud")
    link_cmd = sub.add_parser("dashboard-link", help="print a one-time sign-in link for the dashboard on this machine")
    link_cmd.add_argument("home", type=Path)
    imp = sub.add_parser("import-v2", help="import a V2 workspace into a home folder")
    imp.add_argument("old_workspace", type=Path)
    imp.add_argument("home", type=Path)
    imp.add_argument("--owner-id", type=int, required=True)
    backup_cmd = sub.add_parser("backup", help="archive a home and its SQLite state")
    backup_cmd.add_argument("home", type=Path)
    backup_cmd.add_argument("--keep", type=int, default=7)
    backup_cmd.add_argument("--to", type=Path)
    selftest_cmd = sub.add_parser(
        "selftest", help="try every route and feature that is on, with made-up data, and print what works (what Dom does nightly)",
    )
    selftest_cmd.add_argument("home", type=Path)
    doctor_cmd = sub.add_parser("doctor", help="check instance configuration and health")
    doctor_cmd.add_argument("home", type=Path)
    doctor_cmd.add_argument("--online", action="store_true", help="also contact Telegram and model providers")
    service_cmd = sub.add_parser("install-service", help="install systemd user units for Dom and its backups")
    service_cmd.add_argument("home", type=Path)
    service_cmd.add_argument("--yes", action="store_true", help="write and enable the units")
    service_cmd.add_argument("--force", action="store_true", help="replace existing units with differing contents")
    connect_cmd = sub.add_parser("t3-connect", help="sign in to T3 Code with Supervised access")
    connect_cmd.add_argument("home", type=Path)
    connect_cmd.add_argument("--yes", action="store_true")
    t3_cmd = sub.add_parser("t3-service", help="install the pinned T3 Code systemd user service")
    t3_cmd.add_argument("home", type=Path)
    t3_cmd.add_argument("--yes", action="store_true", help="write and enable the service")
    t3_update_cmd = sub.add_parser("t3-update", help="update the T3 Code service: install, back up, switch, check, roll back on failure")
    t3_update_cmd.add_argument("home", type=Path)
    t3_update_cmd.add_argument("--version", help="the exact t3 version to install (default: the newest release at least 7 days old)")
    t3_update_cmd.add_argument("--yes", action="store_true", help="stop the service and update it")
    deploy_cmd = sub.add_parser(
        "deploy", help="deploy a vX.Y.Z release tag: stage, back up, switch, check health, roll back on failure",
    )
    deploy_cmd.add_argument("home", type=Path)
    deploy_cmd.add_argument("tag", nargs="?", help="release tag, exactly vX.Y.Z")
    deploy_cmd.add_argument(
        "--recover", action="store_true",
        help="instead of deploying: finish or roll back a deploy that died part-way, and save its outcome",
    )
    deploy_cmd.add_argument("--root", type=Path, help="folder holding app and releases (default: this release's)")
    deploy_cmd.add_argument("--expect", help="refuse unless the tag is still this commit")
    deploy_cmd.add_argument("--health-seconds", type=float, default=release.HEALTH_SECONDS)
    restore_cmd = sub.add_parser("restore", help="restore an archive into an empty home")
    restore_cmd.add_argument("archive", type=Path)
    restore_cmd.add_argument("home", type=Path)
    setup_cmd = sub.add_parser("desktop-setup", help="create the local desktop network and firewall rules")
    setup_cmd.add_argument("home", type=Path)
    setup_cmd.add_argument("--yes", action="store_true", help="apply the network and firewall changes")
    check_cmd = sub.add_parser("desktop-check", help="check connectivity from the desktop network")
    check_cmd.add_argument("home", type=Path)
    check_cmd.add_argument("lan_address", help="IPv4 address or <name>.local of a known reachable LAN service")
    check_cmd.add_argument("--lan-port", type=int, default=443)
    check_cmd.add_argument("--public-address", default=None, help="override [desktop] probe_control (port 443)")
    pages_cmd = sub.add_parser("build-page-images", help="set up page pictures for the dashboard's Files page now")
    pages_cmd.add_argument("home", type=Path)
    index_cmd = sub.add_parser("rebuild-index", help="rebuild the graph index from notes and message history")
    index_cmd.add_argument("home", type=Path)
    rotate_cmd = sub.add_parser("rotate-key", help="rotate DOM_MASTER_KEY and re-encrypt all stored secrets")
    rotate_cmd.add_argument("home", type=Path)
    memory_cmd = sub.add_parser("memory", help="maintain Dom's memory")
    memory_sub = memory_cmd.add_subparsers(dest="memory_command", required=True)
    requeue_cmd = memory_sub.add_parser(
        "requeue-import", help="queue approved imported facts no organize placed or confirmed again (counts only)",
    )
    requeue_cmd.add_argument("home", type=Path)
    requeue_mode = requeue_cmd.add_mutually_exclusive_group()
    requeue_mode.add_argument("--dry-run", action="store_true", help="only count (the default)")
    requeue_mode.add_argument(
        "--apply", action="store_true", help="back up state.db, then queue every fact no organize placed or confirmed",
    )
    migrate_cmd = memory_sub.add_parser(
        "migrate", help="move the Markdown notes to layered memory (counts only unless --apply)",
    )
    migrate_cmd.add_argument("home", type=Path)
    migrate_mode = migrate_cmd.add_mutually_exclusive_group()
    migrate_mode.add_argument("--dry-run", action="store_true", help="only count, reading everything read-only (the default)")
    migrate_mode.add_argument(
        "--apply", action="store_true", help="with Dom stopped: back up state.db and the notes, then move them over once",
    )
    eval_cmd = sub.add_parser("eval", help="measure how Dom's replies read against his chats (read-only)")
    eval_sub = eval_cmd.add_subparsers(dest="eval_command", required=True)
    tone_cmd = eval_sub.add_parser(
        "tone", help="print the tell scores, Dom against the room, overall and per chat (numbers only)",
    )
    tone_cmd.add_argument("--home", type=Path, required=True, help="the home whose state.db is read (read-only)")
    tone_cmd.add_argument("--days", type=float, default=3, help="how many days back to measure (default 3)")
    tone_cmd.add_argument("--chat", help="measure one chat only, by its chat id")
    pairs_cmd = eval_sub.add_parser(
        "pairs", help="write a page of blind pairs (a person's reply vs Dom's) for the owner, inside the home",
    )
    pairs_cmd.add_argument("--home", type=Path, required=True, help="the home whose state.db is read (read-only)")
    pairs_cmd.add_argument("--out", type=Path, required=True, help="the page to write, inside the home")
    pairs_cmd.add_argument("--days", type=float, default=14, help="how many days back to draw from (default 14)")
    pairs_cmd.add_argument("--count", type=int, default=40, help="how many pairs (default 40)")
    from dom.bench import cli as bench_cli  # its parser only: the bench itself is imported by its commands

    bench_cli.add_parser(sub)
    args = parser.parse_args(argv)
    if args.command == "eval":
        return cmd_eval(args)
    if args.command == "bench":
        return bench_cli.main(args)
    if args.command in ("desktop-setup", "desktop-check"):
        try:
            config = load_config(args.home)
            if args.command == "desktop-setup":
                settings = config.desktop
                in_vm = desktop_network.in_vm()  # Docker Desktop: iptables in its VM, not here
                script = config.home / "desktop-firewall.sh"
                chains = f"{desktop_network.CHAIN} and {desktop_network.PLUGIN_CHAIN}"
                then = (f"write the {chains} firewall rules for Docker Desktop's VM to {script}" if in_vm else
                        f"install the {chains} firewall rules in DOCKER-USER and INPUT")
                bridges = (f"{settings.network!r} ({settings.subnet}) and {settings.plugin_network!r} "
                           f"({settings.plugin_subnet}, inter-container traffic off)")
                print(f"Ensure the Docker bridges {bridges}, and {then}.", flush=True)
                if not args.yes:
                    print("Dry run. Add --yes to apply the network and firewall changes.")
                    return 0
                if in_vm:
                    desktop_network.create_bridges(config)
                    script.write_text(desktop_network.firewall_script(config))
                    print(f"Wrote {script}. Apply it inside Docker's VM, on every VM start: "
                          "docs/guides/desktop.md#docker-desktop-on-a-mac")
                else:
                    desktop_network.setup(config)
            else:
                desktop_network.check(config, args.lan_address, args.lan_port, args.public_address)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{args.command} failed: {exc}")
            return 1
        return 0
    if args.command == "dashboard-link":
        return cmd_dashboard_link(args.home)
    if args.command == "setup" and args.web:
        if args.module or args.offline or args.studio or args.studio_url or args.new_claim_code:
            print("--web sets up in the browser. Leave out the module, --offline, --studio and --new-claim-code.")
            return 1
        return cmd_setup_web(args.home, args.network_address)
    if args.command == "setup" and args.network_address is not None:
        print("--lan goes with --web.")
        return 1
    if args.command == "setup":
        module = args.module
        if args.studio or args.studio_url:
            if module is not None and module != "studio":
                print("--studio and --studio-url apply only to the studio module.")
                return 1
            module = "studio"
        return onboarding_terminal.run_setup(
            args.home, module=module, offline=args.offline, new_claim_code=args.new_claim_code,
            studio_path=args.studio, studio_url=args.studio_url, running_pid=_running_bot_pid, run_bot=_run_logged,
        )
    if args.command == "doctor":
        return doctor.run(args.home, online=args.online)
    if args.command == "selftest":
        try:
            return selftest.command(args.home, running=_running_bot_pid(args.home) is not None)
        except (OSError, ValueError) as exc:
            print(f"selftest failed: {exc}")
            return 1
    if args.command == "memory":
        if args.memory_command == "migrate":
            return cmd_memory_migrate(args.home, apply=args.apply)
        return cmd_requeue_import(args.home, apply=args.apply)
    if args.command == "rotate-key":
        from dom.secrets import SecretStore, SecretStoreError

        running_pid = _running_bot_pid(args.home)
        if running_pid is not None:
            print(
                f"rotate-key refused: Dom appears to be running (PID {running_pid} in {release.READY}). "
                "Stop Dom first, then run this again, or rotate the key from the dashboard (System -> Access). "
                f"If Dom is not actually running, {release.READY} is stale: delete {Path(args.home) / release.READY} and retry."
            )
            return 1
        store = Store(args.home, load_config(args.home).owner_id)
        try:
            new_kid, count = asyncio.run(SecretStore(store, args.home).rotate_key())
        except (OSError, ValueError, SecretStoreError) as exc:
            print(f"rotate-key failed: {exc}")
            return 1
        finally:
            store.close()
        print(f"Rotated DOM_MASTER_KEY (key {new_kid}) and re-encrypted {count} secret(s).")
        return 0
    if args.command == "build-page-images":
        return cmd_build_page_images(args.home)
    if args.command == "rebuild-index":
        store = Store(args.home, load_config(args.home).owner_id)
        try:
            result = asyncio.run(KnowledgeIndex(store, Home(args.home)).rebuild())
        finally:
            store.close()
        print(f"Indexed {result['facts']} facts and {result['entities']} entities from {result['files']} files.")
        return 0
    if args.command == "deploy":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        try:
            if args.recover != (args.tag is None):
                raise ValueError("give a release tag, or --recover without one")
            layout = release.Layout(args.root.resolve()) if args.root else release.Layout.installed()
            if args.recover:
                recovered = release.recover(layout, args.home.resolve(), health_seconds=args.health_seconds)
                print(recovered.message if recovered else "No unfinished deploy.")
                return 0 if recovered is None or recovered.ok else 1
            release.release_tag(args.tag)
            repo_url = load_config(args.home).update.repo_url
        except (release.DeployError, OSError, ValueError) as exc:
            print(f"deploy refused: {exc}")
            return 1
        result = release.deploy(
            layout, args.home.resolve(), repo_url, args.tag, expect=args.expect, health_seconds=args.health_seconds,
        )
        print(result.message)
        return 0 if result.ok else 1
    if args.command == "install-service":
        try:
            return service.install(args.home, yes=args.yes, force=args.force)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"install-service failed: {exc}")
            return 1
    if args.command == "t3-connect":
        if not args.yes:
            print("Dry run. Add --yes to sign in with Supervised access and save t3-token.json.")
            return 0
        try:
            t3_auth.connect_home(args.home, load_config(args.home).t3)
        except (T3Unavailable, ValueError) as exc:
            print(f"t3-connect failed: {exc}")
            return 1
        print("Signed in to T3 Code with Supervised access.")
        return 0
    if args.command == "t3-service":
        try:
            return t3_service.install(load_config(args.home).t3, yes=args.yes)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"t3-service failed: {exc}")
            return 1
    if args.command == "t3-update":
        return cmd_t3_update(args.home, args.version, yes=args.yes)
    if args.command == "init":
        return cmd_init(args.home, getattr(args, "timezone", None))
    if args.command == "import-v2":
        return cmd_import(args.old_workspace, args.home, args.owner_id)
    if args.command in ("backup", "restore"):
        try:
            if args.command == "backup":
                archive = backup(args.home, keep=args.keep, destination=args.to)
                print(f"{archive} ({archive.stat().st_size} bytes)")
            else:
                restore(args.archive, args.home)
                print(f"Restored {args.home}")
        except (OSError, EOFError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
            print(f"{args.command.capitalize()} failed: {exc}")
            return 1
        return 0
    _log_to_stderr()
    try:
        return RESTART_EXIT if asyncio.run(start(args.home)) else 0
    except SetupError as exc:
        print(f"Setup mode could not start: {exc}")
        return 1
