"""The owner's saved secrets, by name, for approved plugins (stage 5 safety spec §4.4).

A plugin declares the names in plugin.toml (`secrets = ["bus-api-key"]`). Approving that exact version makes a
`plugin_secret` allowance for each (dom.allowances); the owner can remove one on Access, and the next call goes without
it. At call time `granted` reads the values here, in Dom's own code, and the runner puts them in the request line,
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
TAINTED = ("this plugin uses a saved secret, and this reply read outside content, so it can't run now. Ask the owner "
           "to ask again")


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
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(value, str) or len(value) < MIN_SECRET_CHARS:
            log.info("saved secret %r is not handed to plugin %s: shorter than %d characters", name,
                     plugin.manifest.name, MIN_SECRET_CHARS)
            continue
        found[name] = value
    return found


async def options(app: App, plugin: Plugin) -> dict[str, dict[str, str]]:
    """The runner's keyword for this call: `secrets=` for a plugin that declares any, nothing for one that does not."""
    found = await granted(app, plugin)
    return {} if found is None else {"secrets": found}


async def ask_for(app: App, plugin_name: str, name: str) -> dict:
    """The secure entry card for a secret a plugin declares and the owner has not saved: `request_secret`'s own card,
    saving under exactly that name. Raises ValueError with why it could not be sent."""
    return await app.secret_requests.create(
        label=name, reason=f"The plugin {plugin_name} uses it by name. Dom never sees it.", target="secret", key=name,
    )
