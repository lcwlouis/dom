"""Setup mode: a small web server for a home that isn't set up yet, run by `dom run` or `dom setup <home> --web`.

It needs no bot token, model or database. It serves only the sign-in page and the onboarding wizard's API, behind the
one-time link's session, on this machine's loopback (or, with --lan, one private address over TLS). When the required
steps pass, the owner presses Start: the server closes and the same process goes on into `dom run`, so there is one
boot path and no restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import logging
import socket
import tempfile
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from dom.config import load_config
from dom.onboarding import web as steps_web
from dom.onboarding.engine import SetupError
from dom.onboarding.steps.credentials import TELEGRAM, prepare_home
from dom.onboarding.steps.dashboard import default_port
from dom.onboarding.steps.models import OPENROUTER
from dom.web.app import SECURITY_HEADERS, loopback_hosts
from dom.web.auth import fetch_site_ok, same_origin
from dom.web.login import COOKIE, MemorySessions, mint_code
from dom.web.login_page import LOGIN_POSTS, PUBLIC_GETS, PUBLIC_POSTS, login_router
from dom.web.model_settings import is_json

log = logging.getLogger("dom.web")

APP_INDEX = Path(__file__).with_name("static") / "app" / "index.html"
STATIC_APP = Path(__file__).with_name("static") / "app"
MAX_BODY = 16384
IDLE_SECONDS = 3600  # on a terminal, setup mode closes after this long without a request
LAN_SECONDS = 1800  # a --lan listener's whole life
TAILNET = ipaddress.ip_network("100.64.0.0/10")
STEPS, FIELDS, TEST, APPLY, STATE, START = (
    f"/api/onboarding/{name}" for name in ("steps", "fields", "test", "apply", "state", "start")
)
PAGE = "/app/onboarding"
GETS = {STEPS, STATE}
POSTS = {FIELDS, TEST, APPLY, START} | LOGIN_POSTS


@dataclass
class Handover:
    """How setup ended: Dom starts now (`state` is how the dashboard continues), or setup was closed."""

    state: str = ""
    carried_session: str | None = None  # the finishing session's hash, kept signed in for a token-only dashboard


@dataclass
class Controller:
    handover: Handover | None = None
    bot: str = ""
    touched: float = field(default_factory=time.monotonic)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    busy: asyncio.Lock = field(default_factory=asyncio.Lock)  # one step test or save at a time


def setup_port(home: Path) -> int:
    return default_port(load_config(home).web)


def needs_setup(home: Path) -> bool:
    """A brand-new home: nobody has claimed it and a required secret (the bot token, the OpenRouter key) is missing.
    A claimed home with a missing token still fails as it always did, and a wrong token is for the owner to fix."""
    try:
        ctx = steps_web.context(home, "web_setup", lambda _home: None)
    except (OSError, ValueError):
        return False
    return ctx.config.owner_id is None and not (TELEGRAM.current(ctx).configured and OPENROUTER.current(ctx).configured)


def create_setup_app(
    home: Path, *, hosts: frozenset[str], port: int, running_pid: Callable[[Path], int | None],
    sessions: MemorySessions, controller: Controller,
) -> FastAPI:
    web = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    def known(path: str) -> bool:
        return path in PUBLIC_GETS | GETS | POSTS or path == PAGE or path.startswith((f"{PAGE}/", "/static/app/"))

    @web.middleware("http")
    async def protect(request: Request, call_next):
        controller.touched = time.monotonic()
        path = request.url.path
        if request.headers.get("Host", "").lower() not in hosts:
            return PlainTextResponse("Bad host", status_code=400, headers=SECURITY_HEADERS)
        if not known(path):
            response: Response = PlainTextResponse("Not found", status_code=404)
        elif (request.method in ("GET", "HEAD") and path in PUBLIC_GETS) or (request.method == "POST" and path in PUBLIC_POSTS):
            response = await call_next(request)
        elif not ((session := request.cookies.get(COOKIE)) and len(session) <= 128 and await sessions.valid(session)):
            response = PlainTextResponse("Sign in with the link from dom dashboard-link.", status_code=401)
        elif request.method == "POST" and not (is_json(request) and "Origin" in request.headers and same_origin(request, "session")):
            response = PlainTextResponse("Forbidden", status_code=403)
        elif request.method == "GET" and path in GETS and not fetch_site_ok(request, "session"):
            response = PlainTextResponse("Forbidden", status_code=403)
        else:
            response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @web.exception_handler(Exception)
    async def server_error(request: Request, error: Exception):
        log.warning("Setup mode request failed: %s", type(error).__name__)
        return PlainTextResponse("Internal server error", status_code=500, headers=SECURITY_HEADERS)

    def ctx():
        return steps_web.context(home, "web_setup", running_pid, own_port=port)

    async def body(request: Request) -> dict:
        raw = await request.body()
        try:
            data = {} if not raw else (await request.json()) if len(raw) <= MAX_BODY else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise SetupError("Send a JSON object.")
        return data

    @web.exception_handler(SetupError)
    async def refused(request: Request, error: SetupError):
        return JSONResponse({"error": str(error)}, status_code=400)

    @web.get(STEPS)
    async def steps(module: str | None = None) -> dict:
        return steps_web.steps_json(ctx(), module)

    @web.post(FIELDS)
    async def fields(request: Request) -> dict:
        data = await body(request)
        return steps_web.fields_json(ctx(), data.get("step"), data.get("values", {}))

    @web.post(TEST)
    async def test(request: Request) -> dict:
        data = await body(request)
        async with controller.busy:
            return await steps_web.run_test(ctx(), data.get("step"), data.get("values", {}), offline=data.get("offline") is True)

    @web.post(APPLY)
    async def apply(request: Request) -> dict:
        data = await body(request)
        async with controller.busy:
            result = await steps_web.run_apply(
                ctx(), data.get("step"), data.get("values", {}), confirmed=data.get("confirmed") is True,
                offline=data.get("offline") is True,
            )
        if result["test"]["bot"]:
            controller.bot = result["test"]["bot"]
        return result

    @web.get(STATE)
    async def state() -> dict:
        return {"phase": "start" if controller.handover else "setup", **steps_web.claim_state(home, load_config(home).owner_id is not None, bot=controller.bot, show_code=True)}

    @web.post(START)
    async def start(request: Request):
        async with controller.busy:
            now = ctx()
            problems = await asyncio.to_thread(steps_web.required_failures, home, now)
            if problems:
                return JSONResponse({"error": "Dom isn't ready to start.", "problems": problems}, status_code=409)
            if controller.handover is None:
                handover = steps_web.handover_state(now)
                carried = sessions.carried(request.cookies.get(COOKIE, "")) if handover == "local" else None
                controller.handover = Handover(handover, carried)
                controller.done.set()
        return JSONResponse(
            {"handover": controller.handover.state, **steps_web.claim_state(home, load_config(home).owner_id is not None, bot=controller.bot, show_code=True)},
            status_code=202,
        )

    web.include_router(login_router(home, lambda: sessions, PAGE))

    async def page(path: str = "") -> FileResponse:
        if not APP_INDEX.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(APP_INDEX, media_type="text/html")

    web.add_api_route(PAGE, page, methods=["GET", "HEAD"], include_in_schema=False)
    web.add_api_route(f"{PAGE}/{{path:path}}", page, methods=["GET", "HEAD"], include_in_schema=False)
    if STATIC_APP.is_dir():
        web.mount("/static/app", StaticFiles(directory=STATIC_APP), name="app")
    return web


def lan_address(choice: str) -> str:
    """The one private or tailnet address a --lan listener may bind. Public and link-local addresses are refused."""
    if choice == "auto":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect(("192.0.2.1", 9))  # no packet is sent; the system picks the outgoing address
                choice = probe.getsockname()[0]
            except OSError:
                raise SetupError("Could not find this machine's network address. Pass it: --lan <address>.") from None
    try:
        address = ipaddress.ip_address(choice)
    except ValueError:
        raise SetupError("--lan needs an IP address of this machine.") from None
    if address.version != 4 or address.is_loopback or address.is_link_local or address.is_unspecified or not (address.is_private or address in TAILNET):
        raise SetupError("--lan binds only a private (192.168/16, 10/8, 172.16/12) or Tailscale (100.64/10) address.")
    return str(address)


def self_signed(address: str, folder: Path) -> tuple[Path, Path, str]:
    """A one-day certificate for `address`, made for this session. Returns its files and SHA-256 fingerprint."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, address)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    key_file.chmod(0o600)
    return cert_file, key_file, certificate.fingerprint(hashes.SHA256()).hex(":").upper()


async def run(
    home: Path, *, running_pid: Callable[[Path], int | None], tty: bool, say: Callable[[str], None] = print,
    ask: Callable[[str], str] = input, lan: str | None = None, open_browser: Callable[[str], object] = webbrowser.open,
    idle: float = IDLE_SECONDS, lifetime: float | None = None,
) -> Handover | None:
    """Serve setup mode until the owner starts Dom (a Handover), or it is closed (None)."""
    if running_pid(home) is not None:
        raise SetupError("Dom is already running from this home. Use System → Setup in its dashboard, or stop it first.")
    prepare_home(home)  # the claim code exists before anyone is shown the claim line
    port = setup_port(home)
    address = "127.0.0.1"
    with tempfile.TemporaryDirectory(prefix="dom-setup-") as folder:
        tls: tuple[Path, Path, str] | None = None
        if lan is not None:
            if not tty:
                raise SetupError("--lan needs a terminal, so you can confirm it.")
            address = lan_address(lan)
            tls = self_signed(address, Path(folder))
            say(
                f"--lan opens setup to your network at https://{address}:{port} for 30 minutes, over HTTPS with a certificate "
                f"made just now. Your browser will warn about it; check that the warning's SHA-256 fingerprint is\n  {tls[2]}\n"
                "Anyone on your network can reach the sign-in page, but only the link printed here signs in."
            )
            if ask("Type yes to continue: ").strip().lower() != "yes":
                raise SetupError("--lan was not confirmed. Nothing was started.")
            lifetime = LAN_SECONDS if lifetime is None else lifetime
        sessions, controller = MemorySessions(), Controller()
        hosts = loopback_hosts(port) if lan is None else frozenset({f"{address}:{port}"})
        app = create_setup_app(home, hosts=hosts, port=port, running_pid=running_pid, sessions=sessions, controller=controller)
        config = uvicorn.Config(
            app, host=address, port=port, proxy_headers=False, access_log=False, server_header=False, date_header=False,
            timeout_graceful_shutdown=5, log_level="warning",
            ssl_certfile=str(tls[0]) if tls else None, ssl_keyfile=str(tls[1]) if tls else None,
        )
        server = uvicorn.Server(config)
        try:
            listener = config.bind_socket()  # uvicorn exits the process on failure
        except (OSError, SystemExit):
            raise SetupError(
                f"Port {port} on {address} is in use. Stop what is using it, or set [web] port in {home / 'config.toml'}."
            ) from None
        scheme = "https" if tls else "http"
        link = f"{scheme}://{address}:{port}/app/login"
        if tty:
            url = f"{link}#c={mint_code(home)}"
            say(
                f"\nDom needs setting up. Open this link (it works once, for 10 minutes):\n  {url}\n"
                f"A new link: dom dashboard-link {quote(str(home))}"
            )
            if lan is None:
                with contextlib.suppress(Exception):
                    open_browser(url)
        else:
            log.warning("Dom needs setting up: run `dom dashboard-link %s` on this machine for a sign-in link.", home)
        started = time.monotonic()
        with listener:
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not controller.done.is_set() and not task.done():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(controller.done.wait(), timeout=5)
                    now = time.monotonic()
                    if (lifetime is not None and now - started > lifetime) or (tty and now - controller.touched > idle):
                        break
            finally:
                if controller.handover is not None:
                    await asyncio.sleep(0.3)  # the answer to Start reaches the page before the listener closes
                server.should_exit = True
                await asyncio.wait({task})
        if controller.handover is None:
            say("Setup closed without starting Dom. Run dom run (or dom setup --web) to open it again.")
        return controller.handover

