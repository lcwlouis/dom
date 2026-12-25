import importlib.util
import os
import shutil
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from _pytest.faulthandler import fault_handler_stderr_fd_key

import dom.lazy_telegram  # noqa: F401  # first, as in dom/cli.py: before anything imports aiogram
from dom.dispatch import Dispatcher
from dom.presence import Presence
from dom.config import Config, ModelEndpoint
from dom.home import Home
from dom.llm import ChatClient
from dom.store import Store
from dom.store import store as store_module
from dom.telegram import handlers
from tghelpers import BOT_USER, OWNER, Clock, FakeBot, FixedRandom, ModelScript, no_sleep


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Name a hung test. faulthandler_timeout dumps every thread's stack, but an awaiting coroutine's frames aren't in
    it, so the dump alone can't say which test is stuck: write the test's id just before the dump fires, to the same
    uncaptured stderr the dump uses."""
    seconds = item.config.getini("faulthandler_timeout")
    stderr = item.config.stash.get(fault_handler_stderr_fd_key, None)
    timer = None
    if seconds and float(seconds) > 5 and stderr is not None:
        message = f"\nStill running after {float(seconds) - 5:.0f}s: {item.nodeid}\n".encode()
        timer = threading.Timer(float(seconds) - 5, os.write, (stderr, message))
        timer.daemon = True
        timer.start()
    try:
        yield
    finally:
        if timer is not None:
            timer.cancel()


_spec = importlib.util.spec_from_file_location("test_parts", Path(__file__).resolve().parent.parent / "scripts/test_parts.py")
test_parts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(test_parts)
SPREAD_PATHS = {(test_parts.ROOT / name).as_posix() for name in test_parts.SPREAD}


def pytest_configure(config):
    """DOM_TEST_PART=2/10 runs one part of the tests (scripts/test_parts.py), as each of CI's machines does."""
    if text := os.environ.get("DOM_TEST_PART"):
        try:
            config.pluginmanager.register(test_parts.Part(text), "dom-test-part")
        except ValueError as exc:
            raise pytest.UsageError(f"DOM_TEST_PART: {exc}") from None


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config):
    """`-n auto` when only files are named: a file's tests all run on one worker, so more workers than files would each
    import Dom and run nothing. One file runs in this process. A folder, the whole suite or a SPREAD file (whose tests any
    worker takes) still gets a worker per core, and an explicit `-n` never asks here."""
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None  # xdist reads it
    files = {Path(config.invocation_params.dir, arg.partition("::")[0]).resolve() for arg in config.args}
    if not all(path.is_file() and path.as_posix() not in SPREAD_PATHS for path in files):
        return None
    return 0 if len(files) == 1 else min(len(files), os.cpu_count() or 1)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("dist", "no") != "loadfile":
        return None
    from xdist.scheduler import LoadFileScheduling

    class Scheduler(LoadFileScheduling):
        def _split_scope(self, nodeid: str) -> str:
            name = super()._split_scope(nodeid)
            return nodeid if name in test_parts.SPREAD else name

    return Scheduler(config, log)


def pytest_terminal_summary(terminalreporter):
    """On CI, name the files this run spent the most time in: the numbers `scripts/test_parts.py` balances its parts with."""
    if not os.environ.get("CI"):
        return
    spent: dict[str, float] = {}
    for reports in terminalreporter.stats.values():
        for report in reports:
            if isinstance(report, pytest.TestReport):
                name = report.nodeid.partition("::")[0]
                spent[name] = spent.get(name, 0) + report.duration
    terminalreporter.section("slowest test files")
    for name, seconds in sorted(spent.items(), key=lambda item: -item[1])[:25]:
        terminalreporter.write_line(f"{seconds:7.1f}s  {name}")


@pytest.fixture
def store(request, tmp_path):
    """A Store owned by the test module's OWNER, closed afterwards."""
    opened = Store(tmp_path, owner_id=getattr(request.module, "OWNER", OWNER))
    yield opened
    opened.close()


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory):
    """One database migrated to the current version, once per session. A fresh `Store` runs every migration (about
    90 ms, most of a typical test), so a test that needs an empty database is handed a copy of this one instead."""
    path = tmp_path_factory.mktemp("template-db") / "state.db"
    store_module.migrate_database(path)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")  # one self-contained file to copy
    finally:
        conn.close()
    return path, (store_module.MIGRATIONS_DIR, tuple(store_module.MIGRATIONS), store_module.TARGET_VERSION)


@pytest.fixture(autouse=True)
def fresh_databases_start_from_the_template(monkeypatch, migrated_template):
    """`migrate_database` finds no file: start from the template, then run the real function, which finds nothing
    pending. A database a test made itself (an old version it upgrades) already exists, so it migrates for real, as
    does any test that swaps the migrations (`MIGRATIONS`, `MIGRATIONS_DIR`, `TARGET_VERSION`) to start from less."""
    template, migrations = migrated_template
    real = store_module.migrate_database

    def migrate(db_path):
        current = (store_module.MIGRATIONS_DIR, tuple(store_module.MIGRATIONS), store_module.TARGET_VERSION)
        if not Path(db_path).exists() and current == migrations:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, db_path)
        return real(db_path)

    monkeypatch.setattr(store_module, "migrate_database", migrate)


@pytest.fixture(autouse=True)
def lan_probes_answer(monkeypatch):
    """Tests never touch the network: every LAN probe and host address answers from the host unless a test
    says otherwise (the desktop guards count a sandbox timeout only for targets that answer from the host)."""
    from dom.desktop import network

    async def answers(target, seconds=network.PROBE_SECONDS):
        return True

    monkeypatch.setattr(network, "host_answers", answers)


@pytest.fixture(autouse=True)
def no_place_lookups(monkeypatch):
    """Setup looks a typed place up on Open-Meteo. Tests never reach it: every lookup finds nothing (so the owner types
    the coordinates, as before) unless a test sets `dom.world.geocode`, and no answer outlives its test."""
    from dom.onboarding.steps import basics

    monkeypatch.setattr("dom.world.geocode", lambda place: None)
    basics.LOOKUPS.clear()


@pytest.fixture(autouse=True)
def desktop_owners_as_on_linux(monkeypatch):
    """Tests run the workspace ownership check as Linux does (the host sees the container's uid), on any machine; the
    tests of Docker Desktop's owner mapping set it back."""
    monkeypatch.setattr("dom.desktop.sandbox.OWNERS_MAPPED", False)


@pytest.fixture(autouse=True)
def desktop_gateway_guarded(request, monkeypatch):
    """The fake sandbox APIs in tests answer every request, key or not, so the start-time gateway check (issue #233)
    would refuse them all. It passes unless a test is marked `real_gateway`, as the tests of the check itself are."""
    if request.node.get_closest_marker("real_gateway"):
        return
    from dom.desktop.client import SandboxClient

    async def guarded(self):
        return None

    monkeypatch.setattr(SandboxClient, "gateway_open", guarded)


@pytest.fixture(autouse=True)
def desktop_browser_guarded(request, monkeypatch):
    """The fake sandbox APIs in tests cannot run a page, so the start-time browser check (issue #237) passes unless a
    test is marked `real_browser_guard`, as the tests of the check itself are."""
    if request.node.get_closest_marker("real_browser_guard"):
        return
    from dom.desktop.client import SandboxClient

    async def guarded(self):
        return None

    monkeypatch.setattr(SandboxClient, "browser_open", guarded)


@pytest.fixture(autouse=True)
def no_remembered_effort_refusals():
    """A provider's refused effort is remembered for the process (dom.llm.REFUSED_EFFORTS): no refusal outlives its test."""
    from dom import llm

    llm.REFUSED_EFFORTS.clear()
    yield
    llm.REFUSED_EFFORTS.clear()


@pytest.fixture(autouse=True)
def no_real_whatsapp(monkeypatch):
    """No test may find the reader's real folder: the fixed location points nowhere."""
    from dom.whatsapp import paths

    monkeypatch.setattr(paths, "user_home", lambda: Path("/nonexistent/dom-tests"))


@pytest.fixture(scope="session")
def bench_template(tmp_path_factory):
    """The bench's template home (dom.bench.world.make_template), made once per session and copied by every world; and
    no bench run folder is ever handed to Time Machine."""
    from dom import fsutil
    from dom.bench.cases import load_cast
    from dom.bench.world import make_template

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fsutil, "exclude_from_backups", lambda root: None)
        yield make_template(tmp_path_factory.mktemp("bench-template") / "home", load_cast())


@pytest.fixture
def browser(monkeypatch):
    """An authenticated client for the dashboard's ASGI app: `async with browser(app) as client`."""
    from dom.web.app import create_app
    from dom.web.auth import Auth
    from test_web_auth import ORIGIN, TOKEN

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)

    def connect(app):
        config = app.config.model_copy(update={
            "web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN"}),
        })
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(app, Auth(config))),
            base_url=ORIGIN, headers={"Authorization": f"Bearer {TOKEN}"},
        )

    return connect


@pytest_asyncio.fixture
async def make_app(tmp_path):
    apps = []

    def make(owner_id=OWNER, contents=(), home=None):
        """`home`: a directory of its own, for a test that runs two apps side by side (default: the test's tmp_path)."""
        home = tmp_path if home is None else home
        home.mkdir(parents=True, exist_ok=True)
        endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="m", api_key_env=None, input=("text",))  # text-only: no probe call
        config = Config(  # the leak check ships on; tests that are not about it keep their Jev calls to themselves
            home=home, owner_id=owner_id, timezone="UTC", models={"chat": endpoint}, leak_check=False,
        )
        script = ModelScript(*contents)
        client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(script)), sleep=no_sleep)
        store = Store(home, owner_id=owner_id)
        app = handlers.App(
            config=config, home=Home(home), store=store, client=client,
            bot=FakeBot(), bot_username="dombot", sleep=no_sleep, bot_id=BOT_USER.id,
        )
        clock = Clock()
        presence = Presence(store, app.dispatch.presence.tz, FixedRandom(), clock)
        app.dispatch = Dispatcher(app, presence, None, no_sleep, clock)
        apps.append(app)
        app.script = script
        return app

    yield make
    for app in apps:
        await app.self_work.close()
        if app.desktop_worker is not None:
            await app.desktop_worker.close()
        await app.dispatch.close()
        app.store.close()
