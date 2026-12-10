"""The owner's saved secrets, by name, for approved plugins (stage 5 safety spec §4.4).

A plugin declares the names in plugin.toml (`secrets = ["bus-api-key"]`). Approving that exact version makes a
`plugin_secret` allowance for each (dom.allowances); the owner can remove one on Access, and the next call goes without
it. Deleting a secret removes its allowances too, so one saved again under the same name waits for the owner's Allow
on the plugin's review page. At call time `granted` reads the values here, in Dom's own code, and the runner puts them in the request line,
where `_dom.secret(name)` finds them. They are never a tool argument, never in the tool list, and the runner removes
them, in every encoding the tracer knows, from whatever the plugin gives back. A trial, a live check and a page check get
TRIAL_SECRET instead.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from dom import allowances
from dom.tracer import MIN_SECRET_CHARS

if TYPE_CHECKING:
    from dom.plugins.manifest import Plugin
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

# What a plugin's checks get for each secret it declares: plainly not a key, and long enough to be scrubbed like one.
# dom/plugins/domtest.py repeats it for a plugin project's own tests, which cannot import Dom.
TRIAL_SECRET = "not-a-real-secret-dom-trial"
SHORT_LINE = f"too short (needs {MIN_SECRET_CHARS}+ characters)"
OWNER_ONLY = "this plugin uses a saved secret, so it runs only in the owner's own DM"
OWNER_ONLY_PANEL = "This plugin uses a saved secret, so its panel runs only for the owner."
# Asking again in the chat fails again while what marked the reply is still in it (dom.desktop.tools), so the refusal
# says what clears it.
TAINTED = (
    "this plugin uses a saved secret, and this reply read outside content, so it can't run now, and asking again won't "
    "help while that content is still in the chat. Tell the owner why, and what works: typing the plugin's /command "
    "himself, if it has one, or opening its panel on the dashboard. Otherwise: after a photo, file, sticker or GIF he "
    "sent, a few more messages; after a forward, a quote, an inline bot's message or a desktop report, /fresh; after "
    "something read in this reply only (a web page, a tool result), his next message."
)


class Refused(Exception):
    """A call that may not have the plugin's saved secrets: not the owner's own, or `outside` content may steer it."""

    def __init__(self, message: str, *, outside: bool) -> None:
        super().__init__(message)
        self.outside = outside


def refusal(plugin: Plugin, *, owner: bool, outside: bool) -> Refused | None:
    """Why this call may not run `plugin`, if it declares a secret: the call is not the owner's own (his DM, his turn,
    the dashboard he is signed in to), or it may be steered by words he did not write (a reply that read outside
    content, a forwarded, quoted or inline-bot command). None when it may."""
    if not plugin.manifest.secrets:
        return None
    if not owner:
        return Refused(OWNER_ONLY, outside=False)
    if outside:
        return Refused(TAINTED, outside=True)
    return None


async def saved(app: App) -> set[str]:
    """The names of the owner's saved secrets."""
    return {row["key"] for row in await app.store.list_owner_secrets()}


async def granted(app: App, plugin: Plugin) -> dict[str, str] | None:
    """What this call may hand `plugin`: None when it declares no secret, else each declared secret that is saved, still
    allowed for this plugin and long enough to be scrubbed (MIN_SECRET_CHARS), by name. Read anew for every call, so a
    removed allowance or a deleted secret stops the next one. Never logs a value."""
    declared = plugin.manifest.secrets
    if not declared:
        return None
    from dom.secrets import SecretStoreError  # imported here: dom.secrets reaches the Telegram layer

    names = await saved(app)
    found: dict[str, str] = {}
    for name in declared:
        if name not in names or not await app.store.pac_read(
            allowances.allowed, "plugin_secret", name, plugin.manifest.name,
        ):
            continue
        try:
            payload = await app.secrets.get("owner_secret", name)
        except (SecretStoreError, ValueError) as error:
            log.warning("could not unlock saved secret %r for plugin %s: %s", name, plugin.manifest.name,
                        type(error).__name__)
            continue
        value = _value(payload)
        if value is None or len(value) < MIN_SECRET_CHARS:
            log.info("saved secret %r is not handed to plugin %s: shorter than %d characters", name,
                     plugin.manifest.name, MIN_SECRET_CHARS)
            continue
        found[name] = value
    return found


def _value(payload: object) -> str | None:
    """A saved secret's value without spaces at its ends (one saved before Dom stripped them has them), or None."""
    value = payload.get("value") if isinstance(payload, dict) else None
    return value.strip() if isinstance(value, str) else None


async def states(
    app: App, names: tuple[str, ...] | list[str], *, approved: str | None = None,
) -> dict[str, str]:
    """For a plugin's card and review page: each name as "set", "unset", "short" (saved, but under MIN_SECRET_CHARS
    characters, so never handed over) or, for the approved plugin `approved` names, "denied" (saved, but with no
    allowance: deleting a secret removes its allowance, so one saved again under the same name needs a new yes). A
    version not yet approved is never "denied": approving it makes the allowance. Reads values to measure them, and
    never logs one."""
    from dom.secrets import SecretStoreError

    saved_names = await saved(app) if names else set()
    found: dict[str, str] = {}
    for name in names:
        if name not in saved_names:
            found[name] = "unset"
            continue
        try:
            value = _value(await app.secrets.get("owner_secret", name))
        except (SecretStoreError, ValueError):
            value = None  # it can't be read now: a call logs why, so the card does not call it short
        if value is not None and len(value) < MIN_SECRET_CHARS:
            found[name] = "short"
        elif approved is not None and not await app.store.pac_read(allowances.allowed, "plugin_secret", name, approved):
            found[name] = "denied"
        else:
            found[name] = "set"
    return found


async def allow(app: App, plugin: str, name: str) -> None:
    """The owner's yes, from the dashboard, for this approved plugin to use this saved secret again."""
    await app.store.pac_tx(allowances.add, "plugin_secret", name, plugin, via="dashboard")


async def options(app: App, plugin: Plugin, *, owner: bool, outside: bool = False) -> dict[str, dict[str, str]]:
    """The runner's keyword for this call: `secrets=` for a plugin that declares any, nothing for one that does not.
    Every hand-over goes through here, so every one is checked: raises the `refusal`, before reading a value."""
    if (refused := refusal(plugin, owner=owner, outside=outside)) is not None:
        raise refused
    found = await granted(app, plugin)
    return {} if found is None else {"secrets": found}


async def ask_for(app: App, plugin_name: str, name: str) -> dict:
    """The secure entry card for a secret a plugin declares and the owner has not saved: `request_secret`'s own card,
    saving under exactly that name. Raises ValueError with why it could not be sent."""
    return await app.secret_requests.create(
        label=name, reason=f"The plugin {plugin_name} uses it by name. Dom never sees it.", target="secret", key=name,
    )
