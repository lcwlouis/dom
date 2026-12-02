"""Configure dashboard authentication for the existing dashboard server."""

from __future__ import annotations

import secrets
import socket

from dom.config import WebConfig, _read_dotenv
from dom.notice import dashboard_url
from dom.onboarding.engine import (
    WEB_SETUP, Changes, Choice, Context, Field, SetupError, SetupStep, StepState, TestResult, Values, edit_config,
)
from dom.web.auth import Auth, DEV_TOKEN_MIN_LENGTH

TOKEN_ENV = "DOM_DASHBOARD_TOKEN"


def _state(ctx: Context) -> StepState:
    web = ctx.config.web
    detail = "Off" if not web.enabled else "Cloudflare Access" if web.access_team else "This machine only"
    return StepState(web.enabled, detail)


def _fields(ctx: Context, values: Values) -> list[Field]:
    web = ctx.config.web
    default = "keep" if web.enabled else "local" if ctx.first_run else "off"
    choices = (Choice("off", "Off"), Choice("local", "This machine only"), Choice("access", "Cloudflare Access"))
    if web.enabled:
        choices = (Choice("keep", "Keep current settings"), *choices)
    fields = [Field("mode", "Dashboard", "choice", default, choices)]
    mode = values.get("mode", default)
    if mode in ("local", "access"):
        fields.append(Field("port", "Dashboard port", "number", str(web.port)))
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
    port = int(values["port"])
    if mode == "local":
        return WebConfig(
            enabled=True, bind="127.0.0.1", port=port, dev_token_env=TOKEN_ENV,
            public_url=ctx.config.web.public_url, access_emails=list(ctx.config.web.access_emails),
        )
    if not dashboard_url(values["public_url"], ""):
        raise SetupError("Enter the dashboard's HTTPS public URL without credentials, a query or a fragment.")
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
    if web and not (ctx.running and ctx.config.web.enabled and (web.bind, web.port) == (ctx.config.web.bind, ctx.config.web.port)):
        try:
            with socket.create_server(
                (web.bind, web.port), family=socket.AF_INET6 if ":" in web.bind else socket.AF_INET,
            ):
                pass
        except OSError as exc:
            raise SetupError("The dashboard address or port is unavailable. Choose a free listener.") from exc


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
    return TestResult(detail="Cloudflare Access returned a signing key. Configure the tunnel using docs/deploy-dashboard.md.")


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
        detail = "Loopback authentication configured."
    else:
        detail = "After starting, verify the Access origin and login from docs/deploy-dashboard.md."
    return Changes(changed, detail)


DASHBOARD = SetupStep(
    "web", "dashboard", "Dashboard", _fields, _state, _save, _validate, _probe,
    tier="recommended", surfaces=WEB_SETUP,
)
