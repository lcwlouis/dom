"""Terminal renderer and local start/claim flow for the onboarding steps."""

from __future__ import annotations

import asyncio
import getpass
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from dom import doctor, service
from dom.config import _read_dotenv, load_config
from dom.onboarding.engine import (
    Context, Field, Notice, SetupError, SetupStep, Values, answered_steps, mark_answered, safe_text, validate_secret,
)
from dom.onboarding.modules import FIRST_RUN_STEPS, REGISTRY, module_status
from dom.onboarding.notices import TAILSCALE, ZDR_NOTICE
from dom.onboarding.steps.credentials import BOT_CHANGE, TOKEN, prepare_home, require_bot_change_confirmation
from dom.onboarding.steps.integrations import BACKUPS, cron_line, google_redirect
from dom.store.store import OutdatedDatabase

log = logging.getLogger(__name__)
POLL_SECONDS = 2
START_TIMEOUT = 180  # a first start on a Raspberry Pi imports everything and creates its databases from an SD card
ATTEMPTS = 3  # without a terminal, a step with a wrong answer is tried this many times in all
INTERRUPTED = 130  # setup didn't finish: Ctrl-C or the end of the input
YES = {"yes", "y"}


class Halt(SetupError):
    """Asking the step's questions again would not help."""


class BotFailed(SetupError):
    """Dom, run in this terminal, stopped with an error."""

    def __init__(self, reason: str):
        super().__init__(f"Dom could not run: {reason}")
        self.reason = reason


class Terminal:
    def __init__(
        self, *, offline: bool, ask: Callable[[str], str], ask_secret: Callable[[str], str],
        say: Callable[[str], None], tty: bool,
    ):
        self.offline, self.ask, self.ask_secret, self.say, self.tty = offline, ask, ask_secret, say, tty
        self.notices: set[str] = set()
        self.changed = False
        self.bot_username = ""
        self.answers = 0  # questions answered so far, which tells a retry that can differ from one that can't
        self.values: Values = {}  # the answers of the step being asked, so a retry keeps all but the wrong one
        self.exported: list[str] = []  # variables taken from the environment without asking, not yet saved
        self.finished = False  # setup is done and Dom is running in this terminal

    def prompt(self, text: str) -> str:
        try:
            answer = self.ask(text).strip()
        except EOFError:
            if self.tty:
                raise
            return ""
        self.answers += 1
        return answer

    def notice(self, notice: Notice) -> None:
        if notice.id not in self.notices:
            self.say(notice.text)
            self.notices.add(notice.id)

    def secret(self, ctx: Context, item: Field, *, replace_existing: bool, again: bool = False) -> str:
        assert item.secret_env
        disk = _read_dotenv(ctx.home / ".env")
        present = bool(disk.get(item.secret_env))
        if present:
            if not replace_existing or not self.tty or self.prompt(f"{item.label} is set. Replace it? [y/N] ").lower() not in YES:
                return ""
        elif (exported := os.environ.get(item.secret_env)) and not (self.tty and again):  # a retry asks for another
            if not self.tty:
                validate_secret(item.secret_env, exported)
                self.exported.append(item.secret_env)
                return exported
            if self.prompt(f"Found {item.secret_env} in the environment. Save it to .env? [Y/n] ").lower() in {"", *YES}:
                validate_secret(item.secret_env, exported)
                return exported
            return ""
        if not self.tty:
            if not item.required:
                return ""
            raise Halt(f"{item.secret_env} needs a hidden terminal prompt. Run setup in a terminal or export the variable.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                answer = self.ask_secret(f"{item.label} (hidden): ").strip()
        except getpass.GetPassWarning as exc:
            raise Halt("A hidden prompt is unavailable. Run setup in a terminal or export the variable.") from exc
        self.answers += 1
        return answer

    def answer(self, item: Field) -> str | None:
        """The answer to a visible field; None keeps a current value that can't be shown."""
        if item.choices:
            for index, choice in enumerate(item.choices, 1):
                self.say(f"  {index}) {choice.label}")
            answer = self.prompt(f"{item.label} [{item.default or ''}]: ")
            if answer.isdecimal() and 0 < int(answer) <= len(item.choices):
                return item.choices[int(answer) - 1].value
            lower = answer.lower()
            if item.kind == "bool" and lower in ("y", "yes", "n", "no"):
                return "yes" if lower in YES else "no"
            for choice in item.choices:
                if lower == choice.value.lower():
                    return choice.value
        else:
            shown = "current value hidden; Enter keeps it" if item.keeps_current else item.default
            default = f" [{shown}]" if shown else ""
            answer = self.prompt(f"{item.label}{default}: ")
            if answer == "-" and not item.required:
                return ""
            if not answer and item.keeps_current:
                return None
        return answer or item.default or ""

    def step(self, ctx: Context, step: SetupStep, presets: Values | None = None, *, targeted: bool = False) -> None:
        """Ask a step's questions and save it, asking again after an answer that doesn't pass."""
        self.say(f"\n{step.title}")
        if step.id == "google.client":
            redirect = google_redirect(ctx)
            self.say("Enable the Google APIs and configure OAuth consent as described in docs/guides/google.md.")
            self.say(f"Create a Web application OAuth client with this redirect URI: {safe_text(redirect, ctx.config)}")
        attempt, retried = 1, False
        while True:
            answered = self.answers
            try:
                self.attempt(ctx, step, presets, targeted=targeted, again=attempt > 1, retried=retried)
                mark_answered(ctx.home, step.id)
                return
            except Halt:
                raise
            except SetupError as exc:
                asked = self.answers > answered
                if self.tty:  # a first retry also offers to replace a saved key that wasn't asked about
                    again = asked or attempt == 1 and bool(step.fields(ctx))
                else:  # with nothing asked (or the piped input used up), another try could only fail the same way
                    again = asked and attempt < ATTEMPTS
                if not again:
                    raise
                self.say(str(exc))
                self.say("Try again, or press Ctrl-C to stop.")
                # An answer the step named is asked for again alone. Otherwise a command-line value may be what
                # failed, so every question is asked.
                retried = exc.field is not None and exc.field in self.values
                presets = {name: value for name, value in self.values.items() if name != exc.field} if retried else None
            attempt += 1
            ctx = ctx.refresh()

    def attempt(
        self, ctx: Context, step: SetupStep, presets: Values | None, *, targeted: bool, again: bool, retried: bool = False,
    ) -> None:
        self.exported = []
        values = self.values = dict(presets or {})
        kept: set[str] = set()  # hidden current values, left for the step to fill in
        # Re-read the fields after each answer so the renderer never asks for a hidden or irrelevant field.
        while item := next(
            (item for item in step.fields(ctx, values) if item.name not in values and item.name not in kept), None,
        ):
            if item.kind == "secret":
                values[item.name] = self.secret(ctx, item, replace_existing=targeted or again, again=again)
            elif (answer := self.answer(item)) is None:
                kept.add(item.name)
            elif item.choices and answer not in {choice.value for choice in item.choices}:
                raise SetupError(f"Choose one of the options for {item.label}.")  # before asking what depends on it
            else:
                values[item.name] = answer
        used = {item.name for item in step.fields(ctx, values)}
        if retried:  # an answer kept from before may belong to a question the new answer no longer asks
            values = self.values = {name: value for name, value in values.items() if name in used}
        if "url" in (presets or {}) and "url" not in used:  # --studio-url with external APIs, as before the wizard
            del values["url"]
            self.say("The studio address isn't used with external APIs, so it was ignored.")
        if step.id == "telegram.token" and values.get("token") and ctx.running and values["token"] != ctx.config.secret(TOKEN):
            raise Halt("Stop Dom before changing the Telegram bot token.")
        if step.id == "studio":
            self.notice(ZDR_NOTICE)
            if values["path"] == "cloud":
                self.notice(TAILSCALE)
            if targeted and ctx.config.studio.enabled and self.prompt("Apply these studio settings? [y/N] ").lower() not in YES:
                return
        result = asyncio.run(step.test(ctx, values, offline=self.offline))
        if result.status == "fail":
            raise SetupError(result.detail, result.field)
        for notice in result.notices:
            self.notice(notice)
        if step.id == "models.chat" and self.offline and values.get("provider") not in {"keep", "local", "OpenRouter"}:
            self.notice(ZDR_NOTICE)
        if result.detail:
            self.say(result.detail)
        confirmation = result.confirmation
        if step.id == "telegram.token" and self.offline and require_bot_change_confirmation(ctx, values):
            confirmation = BOT_CHANGE
        if confirmation:
            if not self.tty or self.prompt(f"{confirmation} Type yes to continue: ").lower() != "yes":
                raise Halt("Kept the current settings.")
            ctx = replace(ctx, confirmed=ctx.confirmed | {step.id})
        if result.bot_username:
            self.bot_username = result.bot_username
        changes = step.apply(ctx, values)
        self.changed |= changes.changed
        for name in self.exported:
            self.say(f"Saved the exported {name} to .env (there is no terminal to ask first).")
        if changes.detail:
            self.say(changes.detail)

    def settled(self, ctx: Context, step: SetupStep) -> bool:
        """Show a step that is already set (its status, from a check where one can run) instead of asking it again.
        False when it isn't set, or its check now fails: it is asked as usual."""
        state = step.current(ctx)
        if not (step.id in answered_steps(ctx.home) or state.configured and not step.defaulted):
            return False
        result = asyncio.run(step.test(ctx, {}, offline=self.offline))
        if result.status == "fail":
            return False
        for notice in result.notices:
            self.notice(notice)
        if result.bot_username:
            self.bot_username = result.bot_username
        detail = state.detail if self.offline else result.detail or state.detail
        self.say(f"{step.title}: already set{f'. {detail}' if detail else ''}")
        return True

    def change(self, ctx: Context, steps: tuple[SetupStep, ...]) -> Context:
        """One question after a re-run showed what is set: change anything? Then which part, until the answer is no."""
        askable = [step for step in steps if step.fields(ctx)]
        while self.prompt("Change anything? [y/N] ").lower() in YES:
            for number, step in enumerate(askable, 1):
                self.say(f"  {number}) {step.title}")
            answer = self.prompt("Change which? Number or name, Enter to stop: ")
            chosen = next(
                (step for number, step in enumerate(askable, 1)
                 if answer in (str(number), step.id) or answer.lower() == step.title.lower()), None,
            )
            if not answer:
                break
            if chosen is None:
                self.say("Choose one of the numbers or names above.")
                continue
            self.step(ctx, chosen, targeted=True)
            ctx = ctx.refresh()
        return ctx

    def summary(self, ctx: Context) -> str:
        modules = {m.id for m in REGISTRY.values() if not m.platforms or ctx.platform in m.platforms}
        checks = doctor.collect(ctx.home, modules=modules)
        labels = {"unavailable": "Unavailable here", "attention": "Needs attention", "done": "Set up", "not_set_up": "Not set up"}
        for module in REGISTRY.values():
            if (status := module_status(module, ctx, checks)) != "hidden":
                self.say(f"  {module.title}: {labels[status]}")
        if not self.tty:
            return ""
        choices = ", ".join(module.id for module in REGISTRY.values() if module.steps)
        while True:
            answer = self.prompt(f"Module to change ({choices}; Enter to exit): ")
            if not answer or (chosen := REGISTRY.get(answer)) and chosen.steps:
                return answer
            self.say("Choose a module that supports terminal setup.")

    def maybe_edit_soul(self, ctx: Context) -> None:
        if not self.tty or not (editor := os.environ.get("EDITOR")):
            return
        if self.prompt("Edit SOUL.md now? [y/N] ").lower() not in YES:
            return
        try:
            subprocess.run([*shlex.split(editor), str(ctx.home / "SOUL.md")], check=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise SetupError("Could not open SOUL.md in the configured editor.") from None
        if doctor._soul(doctor.Home(ctx.home)).status == "fail":
            raise SetupError("Review SOUL.md before starting Dom.")

    def restart_offer(self, ctx: Context) -> None:
        if not self.changed or not ctx.running:
            return
        self.say("Restart Dom to apply the changes.")
        if not self.tty or not _matching_service(ctx.home):
            return
        if self.prompt("Restart the matching Dom user service now? [y/N] ").lower() in YES:
            try:
                subprocess.run(service.RESTART, check=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                raise SetupError("Could not restart the Dom user service. Check systemctl --user status dom.") from None

    def start(self, ctx: Context, run_bot: Callable[[Path], Awaitable[bool]]) -> int:
        command = f"dom run {shlex.quote(str(ctx.home))}"
        self.say(f"Start command: {command}")
        if self.offline or not self.tty:
            self.claim_line(ctx)
            return 0
        if ctx.running:
            return asyncio.run(self.wait_for_service(ctx, timeout=START_TIMEOUT))
        systemd = _user_systemd(ctx.platform)
        if systemd and self.prompt("Install and start the Dom user service and backup timer? [Y/n] ").lower() in {"", *YES}:
            try:
                if service.install(ctx.home, yes=True, force=False):
                    raise SetupError("The Dom user service installation failed.")
            except (OSError, ValueError, subprocess.SubprocessError):
                self.say("Could not install and start the Dom user service. Review any existing units and systemctl --user status dom.")
            else:
                return asyncio.run(self.wait_for_service(ctx, timeout=START_TIMEOUT))
        if systemd and _service_may_run():  # a failed install can leave it enabled, and systemd retries it
            self.say(
                "The Dom user service is running or enabled, so running Dom here too could start a second copy. "
                "Check systemctl --user status dom, or stop it with systemctl --user disable --now dom.service."
            )
            here = self.prompt("Run Dom in this terminal anyway? [y/N] ").lower() in YES
        else:
            here = self.prompt("Run Dom in this terminal? [Y/n] ").lower() in {"", *YES}
        if not here:
            self.claim_line(ctx)
            return 0
        try:
            return asyncio.run(self.foreground(ctx, run_bot))
        except KeyboardInterrupt:
            if not self.finished:
                raise
            return self.stopped(ctx.home, restart=False)

    def stopped(self, home: Path, *, restart: bool) -> int:
        what = "asked to restart" if restart else "stopped"
        self.say(f"Dom {what}. Start Dom again with: dom run {shlex.quote(str(home))}")
        return 75 if restart else 0  # same restart exit status as dom run

    def claim_line(self, ctx: Context) -> None:
        with_code = self.tty
        config = load_config(ctx.home)
        if config.owner_id is not None:
            return
        target = "your bot's private chat"
        if self.bot_username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", self.bot_username):
            target = f"https://t.me/{self.bot_username}"
        try:
            code = (ctx.home / ".claim").read_text().strip() if with_code else ""
        except FileNotFoundError:
            return
        self.say(f"In Telegram, open {target} and send /claim {code or '<code from the .claim file>'}.")

    async def wait_for_service(self, ctx: Context, *, timeout: float | None = None) -> int:
        """Wait for Dom to be ready and claimed. Without a timeout the caller watches Dom itself (the foreground run,
        where a slow first start must not be cancelled)."""
        clock = asyncio.get_running_loop().time
        deadline = None if timeout is None else clock() + timeout
        while not ctx.running:
            if deadline is not None and clock() >= deadline:
                raise SetupError(
                    f"Dom was not ready after {timeout:.0f} seconds. It may still be starting: check systemctl --user "
                    "status dom and the service journal, then run setup again."
                )
            await asyncio.sleep(POLL_SECONDS)
        await self.wait_for_claim(ctx)
        return 0

    async def wait_for_claim(self, ctx: Context) -> None:
        self.claim_line(ctx)
        if load_config(ctx.home).owner_id is None:
            self.say("Waiting for the claim. Press Ctrl-C to finish later (the code stays in .claim until used).")
            while load_config(ctx.home).owner_id is None:
                if not ctx.running:
                    raise SetupError("Dom stopped before the claim. Check its startup output and try again.")
                await asyncio.sleep(POLL_SECONDS)
        self.say("Claimed.")
        if ctx.config.web.enabled and ctx.config.web.access_team:
            await self.check_access(ctx)
        result = await asyncio.to_thread(BACKUPS.apply, ctx.refresh(), {})
        if result.detail:
            self.say(result.detail)
        for check in await asyncio.to_thread(doctor.collect, ctx.home):
            if check.status != "ok":
                self.say(safe_text(doctor.format_check(check), ctx.config))
        self.say("Ready. Run dom setup with a module name to add Search, Google or Studio.")

    async def foreground(self, ctx: Context, run_bot: Callable[[Path], Awaitable[bool]]) -> int:
        task = asyncio.create_task(_run_here(ctx, run_bot))
        wizard = asyncio.create_task(self.wait_for_service(ctx))
        try:
            done, _ = await asyncio.wait({task, wizard}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                restart = await task  # raises BotFailed with Dom's own reason
                if not wizard.done():  # a requested stop (Ctrl-C reaches Dom's own handler) before the claim
                    self.say("Dom stopped before setup could finish. Run dom setup again to continue.")
                    return 75 if restart else INTERRUPTED
            await wizard
            self.finished = True
            self.say("Dom is running in this terminal. Press Ctrl-C to stop it.")
            try:
                restart = await task
            except BotFailed as exc:
                self.say(f"Dom stopped: {exc.reason}")
                return 1
            return self.stopped(ctx.home, restart=restart)
        finally:
            for pending in (task, wizard):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, wizard, return_exceptions=True)

    async def check_access(self, ctx: Context) -> None:
        web = ctx.config.web
        bind = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(web.bind, web.bind)
        host = f"[{bind}]" if ":" in bind else bind
        try:
            async with httpx.AsyncClient(timeout=8, trust_env=False) as http:
                origin = await http.get(f"http://{host}:{web.port}/app")
                public = await http.get(web.public_url)
            redirected = urlsplit(public.headers.get("location", ""))
            if origin.status_code == 403 and public.is_redirect and (
                redirected.scheme == "https" and redirected.hostname == f"{web.access_team.lower()}.cloudflareaccess.com"
            ):
                self.say("Cloudflare Access protects the dashboard.")
                return
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            pass
        self.say("Verify the dashboard origin and Cloudflare Access redirect using docs/guides/dashboard.md.")


async def _run_here(ctx: Context, run_bot: Callable[[Path], Awaitable[bool]]) -> bool:
    try:
        return await run_bot(ctx.home)
    except SystemExit as exc:  # how run() gives its reason; let through, it would end the event loop unexplained
        reason = exc.code if isinstance(exc.code, str) else f"exit status {exc.code}"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    raise BotFailed(safe_text(reason, ctx.config))


def _service_may_run() -> bool:
    """Whether systemd runs dom.service now or may start it later; True when that can't be told."""
    for command in (service.IS_ACTIVE, service.IS_ENABLED):
        try:
            if subprocess.run(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=5,
            ).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            return True
    return False


def _user_systemd(platform: str) -> bool:
    if platform != "linux":
        return False
    try:
        return subprocess.run(
            ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, timeout=5,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _matching_service(home: Path) -> bool:
    if not _user_systemd(sys.platform):
        return False
    try:
        app, python = service._app_and_python()
        unit = service.user_unit_folder() / "dom.service"
        return unit.read_text() == service.render_units(app, python, home)[unit.name]
    except (OSError, ValueError):
        return False


def run_setup(
    home: Path, *, module: str | None, offline: bool, new_claim_code: bool, studio_path: str | None, studio_url: str,
    running_pid: Callable[[Path], int | None], run_bot: Callable[[Path], Awaitable[bool]],
    ask: Callable[[str], str] | None = None, ask_secret: Callable[[str], str] | None = None,
    say: Callable[[str], None] = print, tty: bool | None = None,
) -> int:
    log_http = logging.getLogger("httpx")
    old_level = log_http.level
    log_http.setLevel(logging.WARNING)
    try:
        home = home.resolve()
        created = prepare_home(home, new_claim_code=new_claim_code)
        config = load_config(home)
        if new_claim_code and config.owner_id is not None:
            say("Dom is already claimed; the claim code is unchanged.")
        ctx = Context(home, config, running_pid, first_run=config.owner_id is None, offline=offline)
        terminal = Terminal(offline=offline, ask=ask or input, ask_secret=ask_secret or getpass.getpass, say=say,
                            tty=sys.stdin.isatty() if tty is None else tty)
        if created:
            say(f"Created {home}.")
        if offline:
            say("Offline setup. Live checks are skipped and saved values are untested.")
        if module is None and not ctx.first_run:
            module = terminal.summary(ctx)
            if not module:
                return 0
        if module is not None:
            selected = REGISTRY.get(module)
            if not selected or not selected.steps:
                raise SetupError("Choose a module that supports terminal setup.")
            presets = {}
            if module == "studio" and studio_path:
                presets["path"] = studio_path
            if module == "studio" and studio_url:
                presets["url"] = studio_url
            for step in selected.steps:
                terminal.step(ctx, step, presets, targeted=True)
                ctx = ctx.refresh()
            if module == "persona":
                terminal.maybe_edit_soul(ctx)
            elif module == "backups" and not _user_systemd(ctx.platform):
                say(f"Optional daily cron entry: {cron_line(ctx)}")
            terminal.restart_offer(ctx)
            return 0
        kept = False
        for step in FIRST_RUN_STEPS:
            if terminal.settled(ctx, step):
                kept = True
                continue
            terminal.step(ctx, step)
            ctx = ctx.refresh()
            if step.id == "soul":
                terminal.maybe_edit_soul(ctx)
        if kept and terminal.tty:
            ctx = terminal.change(ctx, FIRST_RUN_STEPS)
        terminal.restart_offer(ctx)
        return terminal.start(ctx, run_bot)
    except (KeyboardInterrupt, EOFError):
        say("\nSetup interrupted. Run dom setup again to continue.")
        return INTERRUPTED
    except SetupError as exc:
        say(f"Setup stopped: {exc}")
        return 1
    except (OSError, ValueError, sqlite3.Error, OutdatedDatabase, SystemExit, httpx.HTTPError):
        log.warning("The terminal onboarding flow stopped before completion.")
        say("Setup stopped. Check the home, configuration and connectivity, then run setup again.")
        return 1
    finally:
        log_http.setLevel(old_level)
