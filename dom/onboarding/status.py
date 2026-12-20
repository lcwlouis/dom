"""The setup checklist: one row per module, derived from the config, `.env`, the store and doctor, never stored."""

from __future__ import annotations

import threading
import time

from dom import doctor, selftest
from dom.onboarding.engine import Context, safe_text
from dom.onboarding.modules import REGISTRY, Module, module_status

TTL = 60  # seconds an offline answer is reused
PLUGIN_TTL = 3600  # the bubblewrap self-test is slow
ONLINE_INTERVAL = 30  # seconds between online checks of one module
DOCS = "docs/guides/troubleshooting.md"

_cache: dict[str, tuple[float, object]] = {}
_online_lock = threading.Lock()
_plugin_lock = threading.Lock()


def _cached(key: str, ttl: float, make):
    now = time.monotonic()
    if (hit := _cache.get(key)) and now - hit[0] < ttl:
        return hit[1]
    value = make()
    _cache[key] = (now, value)
    return value


def forget() -> None:
    """Drop what was remembered, so the next list is read fresh (after a setup step saved something). Online answers
    stay: a save never makes the live services answer sooner than their interval."""
    for key in [key for key in _cache if not key.startswith("online:")]:
        _cache.pop(key, None)


def _checks(ctx: Context, quick: bool) -> tuple[list[doctor.Check], bool]:
    modules = {m.id for m in REGISTRY.values() if (not m.platforms or ctx.platform in m.platforms) and m.id != "plugins"}
    checks = _cached(f"checks:{ctx.home}", TTL, lambda: doctor.collect(ctx.home, modules=modules))
    if "plugins" in {m.id for m in REGISTRY.values() if not m.platforms or ctx.platform in m.platforms}:
        key = f"plugins:{ctx.home}"
        if quick:
            # Never wait behind a cold Docker or bubblewrap probe. Only a
            # complete, unexpired result can supply the Plugins row.
            hit = _cache.get(key)
            if not hit or time.monotonic() - hit[0] >= PLUGIN_TTL:
                return checks, True
            plugins = hit[1]
        else:
            with _plugin_lock:
                plugins = _cached(key, PLUGIN_TTL, lambda: doctor.collect(ctx.home, modules={"plugins"}))
        checks = [*checks, *plugins]
    return checks, False


def _detail(module: Module, ctx: Context, checks: list[doctor.Check]) -> str:
    mine = [check for check in checks if check.module == module.id]
    worst = next((check for check in mine if check.status == "fail"), None) or next(
        (check for check in mine if check.status == "warn"), None,
    )
    if worst is not None:
        if module.id == "plugins" and worst.name == "network plugins":
            return "Plugins that need internet are off because their network is not ready. Offline plugins still work. Check the desktop setup on the machine Dom runs on."
        return worst.detail
    if module.id == "models":
        return "\n".join(f"{label}: {ctx.config.models[role].model}" for label, role in (("Chat model", "chat"), ("Jev", "triage")) if role in ctx.config.models)
    lines = [step.current(ctx).detail for step in module.steps if step.current(ctx).detail]
    return " ".join(lines) or next((check.detail for check in mine), "")


def row(module: Module, ctx: Context, checks: list[doctor.Check]) -> dict:
    status = module_status(module, ctx, checks)
    browser = any(ctx.surface in step.surfaces for step in module.steps)
    detail = safe_text(_detail(module, ctx, checks), ctx.config)
    return {
        "id": module.id, "title": module.title, "tier": module.tier, "status": status,
        "detail": detail,
        # Where a step can't run in the browser (the bot token), the row says what to run on the host instead.
        "set_up": f"/app/setup/{module.id}" if browser else "",
        "command": "" if browser or (module.id == "desktop" and "dom desktop-setup" in detail) else module.command,
        "card_href": module.card_href,
        "docs": f"{DOCS}#{module.doc_anchor}" if module.doc_anchor and status == "attention" else "",
        "can_test": bool(module.check_ids),
    }


def rows(ctx: Context, *, quick: bool = False) -> dict:
    """Return the full checklist unless the dashboard opts into a partial first paint."""
    checks, pending = _checks(ctx, quick)
    items = [
        row(module, ctx, checks) for module in REGISTRY.values()
        if not (pending and module.id == "plugins") and module.available(ctx.config)
    ]
    return {
        **({"plugins_pending": True} if pending else {}),
        "rows": items, "required_failing": sum(item["tier"] == "required" and item["status"] == "attention" for item in items),
        "selftest": selftest.summary(ctx.home, ctx.config),  # the last nightly self-test, one line; None until one has run
    }


def online(ctx: Context, module_id: str) -> list[dict]:
    """A module's online checks, at most one run per module every ONLINE_INTERVAL seconds."""
    module = REGISTRY.get(module_id)
    if module is None or not module.available(ctx.config) or (module.platforms and ctx.platform not in module.platforms):
        raise KeyError(module_id)
    key = f"online:{ctx.home}:{module_id}"
    with _online_lock:  # one run per module at a time; a second caller waits and gets the first one's answer
        now = time.monotonic()
        if (hit := _cache.get(key)) and now - hit[0] < ONLINE_INTERVAL:
            return hit[1]
        checks = [
            {"status": check.status, "name": check.name, "id": check.id, "detail": safe_text(check.detail, ctx.config)}
            for check in doctor.collect(ctx.home, online=True, modules={module_id})
        ]
        _cache[key] = (time.monotonic(), checks)  # a failed answer counts too: asking again is not free
        return checks

