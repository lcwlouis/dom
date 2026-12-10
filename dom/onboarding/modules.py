"""Ordered setup modules and their derived status."""

from __future__ import annotations

from dataclasses import dataclass

from dom import doctor
from dom.config import Config
from dom.onboarding.engine import Context, Step, Tier
from dom.onboarding.steps.basics import BASICS, PERSONA, SLEEP, SPEND
from dom.onboarding.steps.credentials import TELEGRAM
from dom.onboarding.steps.dashboard import DASHBOARD
from dom.onboarding.steps.integrations import BACKUPS, GOOGLE
from dom.onboarding.steps.jobs import PREREQ, SWITCH
from dom.onboarding.steps.models import CHAT, JEV, OPENROUTER, SEARCH
from dom.onboarding.steps.studio import STUDIO


@dataclass(frozen=True)
class Module:
    id: str
    title: str
    tier: Tier
    steps: tuple[Step, ...] = ()
    check_ids: tuple[str, ...] = ()
    card_href: str = ""
    doc_anchor: str = ""
    platforms: frozenset[str] = frozenset()
    host_command: str = ""

    @property
    def command(self) -> str:
        return self.host_command or (f"dom setup <home> {self.id}" if self.steps else "")

    def available(self, config: Config) -> bool:
        return True

    def configured(self, ctx: Context) -> bool:
        if self.steps:
            return all(step.current(ctx).configured for step in self.steps)
        match self.id:
            case "owner":
                return ctx.config.owner_id is not None
            case "gifs":
                return bool(ctx.config.secret("KLIPY_API_KEY"))
            case "stt":
                return bool(ctx.config.stt and ctx.config.stt.base_url)
            case "desktop":
                return bool(ctx.config.desktop_hosts)
            case "plugins":
                return doctor.choose_runner(
                    ctx.home, None, ctx.config.desktop, ctx.config.web.port,
                ).unavailable() is None
            case "t3":
                return ctx.config.t3.enabled
            case "assistant":
                return ctx.config.assistant.enabled
        return False


def module_status(module: Module, ctx: Context, checks: list[doctor.Check]) -> str:
    """`done`, `attention` (a failing check, or a warning on a module that is set up), `not_set_up`, `unavailable`
    (not on this platform) or `hidden` (the feature isn't in this release)."""
    if not module.available(ctx.config):
        return "hidden"
    if module.platforms and ctx.platform not in module.platforms:
        return "unavailable"
    ready = module.configured(ctx)
    attention = any(
        check.module == module.id and (check.status == "fail" or (ready and check.status == "warn")) for check in checks
    )
    return "attention" if attention else "done" if ready else "not_set_up"


REGISTRY = {
    item.id: item for item in (
        Module("telegram", "Telegram", "required", (TELEGRAM,), ("telegram.token", "telegram.privacy", "telegram.menu"), doc_anchor="telegram.token"),
        Module("owner", "Owner", "required", check_ids=("owner",), doc_anchor="owner"),
        Module("models", "Models", "required", (OPENROUTER, CHAT, JEV), ("models.chat", "models.triage", "openrouter.spend"), "/app/system?section=models", "models.chat"),
        Module("basics", "Time and place", "required", (BASICS, SLEEP), ("timezone",), doc_anchor="timezone"),
        Module("persona", "Persona", "optional", (PERSONA,), ("soul",), "/app/memory", "soul"),
        Module("spend", "Spend", "recommended", (SPEND,), card_href="/app/system/spend"),
        Module("dashboard", "Dashboard", "recommended", (DASHBOARD,), ("web",), doc_anchor="web"),
        Module("backups", "Backups", "recommended", (BACKUPS,), ("backups", "disk"), doc_anchor="backups"),
        Module("search", "Search", "optional", (SEARCH,), ("models.search",), "/app/system?section=models", "models.search"),
        Module("google", "Google", "optional", (GOOGLE,), ("google.client", "google.connected"), "/app/system?section=services", "google.client"),
        Module("studio", "Studio", "optional", (STUDIO,), ("studio",), "/app/system?section=services", "studio"),
        Module(
            "jobs", "Scheduled jobs", "optional", (PREREQ, SWITCH), ("jobs.prereq", "jobs.budget", "jobs.paused", "jobs.search", "jobs.runs"),
            "/app/work/jobs", "jobs.prereq",
        ),
        Module("gifs", "GIFs", "optional", check_ids=("gifs",), card_href="/app/system?section=services", doc_anchor="gifs"),
        Module("stt", "Voice in", "optional", check_ids=("stt",), card_href="/app/system?section=providers", doc_anchor="stt"),
        Module("desktop", "Desktop", "optional", check_ids=("desktop", "workspace", "self-work"), card_href="/app/system?section=services",
               doc_anchor="desktop", host_command="dom desktop-setup <home>"),
        Module("plugins", "Plugins", "optional", check_ids=("bwrap", "plugin.sandbox"), doc_anchor="bwrap", platforms=frozenset({"linux"})),
        Module("t3", "T3 Code", "optional", check_ids=("t3",), card_href="/app/system?section=services", doc_anchor="t3",
               host_command="dom t3-service <home>"),
        Module("assistant", "Assistant mode", "optional", card_href="/app/system?section=permissions"),
    )
}
CLI_MODULES = tuple(module.id for module in REGISTRY.values() if module.steps)
FIRST_RUN_STEPS = (TELEGRAM, OPENROUTER, CHAT, JEV, BASICS, SLEEP, PERSONA, SPEND, DASHBOARD)
