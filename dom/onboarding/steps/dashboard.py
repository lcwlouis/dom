"""Configure dashboard authentication for the existing dashboard server."""

from __future__ import annotations

import secrets
import shlex
import socket
from urllib.parse import urlsplit

from dom.config import WebConfig, _read_dotenv, set_dotenv_many
from dom.notice import dashboard_url
from dom.onboarding.engine import (
    WEB_SETUP, Changes, Choice, Context, Field, SetupError, SetupStep, StepState, TestResult, Values, edit_config,
)
from dom.web.auth import Auth, DEV_TOKEN_MIN_LENGTH, _is_loopback

TOKEN_ENV = "DOM_DASHBOARD_TOKEN"
DEFAULT_PORT = 8484  # offered to a dashboard never set up: the media studio (and llama.cpp) default to 8080


def on_listener(url: str, bind: str, port: int) -> bool:
    """Whether `url` reaches the listener on this machine's `bind` and `port`."""
    parts = urlsplit(url)
    if (parts.port or (443 if parts.scheme == "https" else 80)) != port:
        return False
    host = parts.hostname or ""
    return host == bind or _is_loopback(host) and (_is_loopback(bind) or bind in ("0.0.0.0", "::"))


def default_port(web: WebConfig) -> int:
    """The dashboard port offered to a home that never set one: not the studio's 8080."""
    untouched = not web.enabled and not web.public_url and web.port == WebConfig.model_fields["port"].default
    return DEFAULT_PORT if untouched else web.port


def _default_port(ctx: Context) -> int:
    return ctx.own_port or default_port(ctx.config.web)


def _state(ctx: Context) -> StepState:
    web = ctx.config.web
    # A public address without Cloudflare Access (a Tailscale Serve name) reaches it too: /setup links that address.
    public = urlsplit(web.public_url.strip()).netloc
    detail = (
        "Off" if not web.enabled else "Cloudflare Access" if web.access_team
        else f"This machine and {public}" if public else "This machine only"
    )
    return StepState(web.enabled, detail)


def _fields(ctx: Context, values: Values) -> list[Field]:
    web = ctx.config.web
    default = "keep" if web.enabled else "local" if ctx.first_run else "off"
    choices = (
        Choice("off", "Off"), Choice("local", "This machine only (token; a plain browser needs Cloudflare Access)"),
        Choice("access", "Cloudflare Access"),
    )
    if web.enabled:
        choices = (Choice("keep", "Keep current settings"), *choices)
    fields = [Field("mode", "Dashboard", "choice", default, choices)]
    mode = values.get("mode", default)
    if mode in ("local", "access"):
        fields.append(Field("port", "Dashboard port", "number", str(_default_port(ctx))))
    if mode == "access":
        fields.extend([
            Field("team", "Cloudflare Access team", default=web.access_team, required=True),
            Field("audience", "Cloudflare Access audience tag", default=web.access_aud, required=True),
            Field("public_url", "Dashboard HTTPS address", default=web.public_url, required=True),
            Field("emails", "Allowed emails, comma separated (optional)", default=", ".join(web.access_emails)),
            Field("bind", "Dashboard listener address", default=web.bind, required=True),
        ])
    return fields


def _settings(ctx: Context, values: Values) -> WebConfig | None:
    mode = values["mode"]
    if mode in ("keep", "off"):
        return None
    try:
        port = int(values["port"])
    except ValueError:
        raise SetupError("Enter the dashboard port as a number, like 8090.", "port") from None
    if mode == "local":
        return WebConfig(
            enabled=True, bind="127.0.0.1", port=port, dev_token_env=TOKEN_ENV,
            public_url=ctx.config.web.public_url, access_emails=list(ctx.config.web.access_emails),
        )
    if not dashboard_url(values["public_url"], ""):
        raise SetupError("Enter the dashboard's HTTPS public URL without credentials, a query or a fragment.", "public_url")
    web = WebConfig(
        enabled=True, bind=values["bind"], port=port, access_team=values["team"], access_aud=values["audience"],
        access_emails=[part.strip() for part in values.get("emails", "").split(",") if part.strip()],
        public_url=values["public_url"].rstrip("/"),
    )
    Auth(ctx.config.model_copy(update={"web": web}))
    return web


def _validate(ctx: Context, values: Values) -> None:
    try:
        web = _settings(ctx, values)
    except ValueError as exc:
        if isinstance(exc, SetupError):
            raise
        raise SetupError("Check the dashboard port and authentication settings.") from exc
    studio = ctx.config.studio
    if web and studio.enabled and studio.base_url and on_listener(studio.base_url, web.bind, web.port):
        raise SetupError(f"Port {web.port} is the media studio's address. Choose another dashboard port.", "port")
    if web and web.port != ctx.own_port and not (
        ctx.running and ctx.config.web.enabled and (web.bind, web.port) == (ctx.config.web.bind, ctx.config.web.port)
    ):
        try:
            with socket.create_server(
                (web.bind, web.port), family=socket.AF_INET6 if ":" in web.bind else socket.AF_INET,
            ):
                pass
        except OSError as exc:
            raise SetupError(f"Port {web.port} on {web.bind} is unavailable. Choose a free port.", "port") from exc


async def _probe(ctx: Context, values: Values) -> TestResult:
    web = _settings(ctx, values)
    if web is None or not web.access_team:
        return TestResult()
    assert ctx.http is not None
    async def fetch(url: str) -> dict:
        response = await ctx.http.get(url, follow_redirects=False)
        response.raise_for_status()
        return response.json()

    auth = Auth(ctx.config.model_copy(update={"web": web}), fetch_jwks=fetch)
    await auth._reload()
    if not auth._keys:
        raise SetupError("Cloudflare Access did not return a usable signing key. Check the team and application.")
    return TestResult(detail="Cloudflare Access returned a signing key. Configure the tunnel using docs/guides/dashboard.md.")


def _save(ctx: Context, values: Values) -> Changes:
    if values["mode"] == "keep":
        return Changes()
    if values["mode"] == "off":
        if not ctx.config.web.enabled:
            return Changes()

        def disable(document) -> None:
            document.setdefault("web", {})["enabled"] = False

        return Changes(edit_config(ctx.home, disable, expected=ctx.config), "Dashboard disabled.")
    web = _settings(ctx, values)
    assert web is not None
    keys = {}
    if web.dev_token_env and len(_read_dotenv(ctx.home / ".env").get(TOKEN_ENV, "")) < DEV_TOKEN_MIN_LENGTH:
        keys[TOKEN_ENV] = secrets.token_urlsafe(32)

    def mutate(document) -> None:
        if web != ctx.config.web:
            table = document.setdefault("web", {})
            for name, value in web.model_dump().items():
                if getattr(ctx.config.web, name) != value:
                    table[name] = value

    changed = edit_config(ctx.home, mutate, secrets=keys, expected=ctx.config)
    if web.dev_token_env:
        return Changes(changed, _local_help(ctx, web.port))
    if TOKEN_ENV in _read_dotenv(ctx.home / ".env"):  # Access replaces the local token; don't leave it lying about
        changed |= set_dotenv_many(ctx.home, {TOKEN_ENV: None}, private=True)
    return Changes(changed, "After starting, verify the Access origin and login from docs/guides/dashboard.md.")


def _local_help(ctx: Context, port: int) -> str:
    """How to reach a token-only dashboard. Never the token itself, only where it is."""
    return (
        f"While Dom runs, the dashboard is at http://127.0.0.1:{port}/app on this machine. "
        f"Its token is {TOKEN_ENV} in {ctx.home / '.env'}.\n"
        "There is no sign-in page for the token: each request must send the header "
        f"Authorization: Bearer <value of {TOKEN_ENV}>, from curl or a browser extension that adds headers. "
        f"From another computer, forward the port first: ssh -L {port}:127.0.0.1:{port} <this machine>.\n"
        f"For a normal browser sign-in, set up Cloudflare Access: dom setup {shlex.quote(str(ctx.home))} dashboard "
        "(docs/guides/dashboard.md)."
    )


DASHBOARD = SetupStep(
    "web", "dashboard", "Dashboard", _fields, _state, _save, _validate, _probe,
    tier="recommended", surfaces=WEB_SETUP,
)
