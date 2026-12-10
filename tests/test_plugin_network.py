"""Network plugins (plugins-as-builds spec §4): sample pages saved before a build's internet is cut, offline tests and
the receipt's network line, and the owner's live check after review, which Approve waits for (decision 2)."""

import json

import pytest

from dom import projects, proposals
from dom.desktop import samples
from dom.plugins.registry import LIVE_FIRST, LIVE_TRIES
from test_build_fixtures import run_fixture
from test_desktop_worker import worker_for
from test_plugin_tools import JSON, MANIFEST, decide, draft, mark_reviewed, review_api, status
from tghelpers import OWNER

# LAN addresses and names, built from parts so the public-data check (scripts/check_public.py) reads no real one.
HOME_LAN = "192.168." + "1.20"
OFFICE_LAN = "10.0." + "0.1"
PRINTER = "printer" + ".local"
NAS = "nas" + ".lan"
ONLINE = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
INVALID = "not a tool call"


# ---- sample URLs -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://api.example.org/now", f"https://{HOME_LAN}/", f"https://{OFFICE_LAN}/x", "https://[::1]/", "https://localhost/",
    f"https://{PRINTER}/", f"https://{NAS}/", "https://router/", "https://api.example.org:8443/",
    "https://user:pass@api.example.org/", "ftp://api.example.org/", "https://api.example.org/a b", "",
])
def test_a_sample_url_is_public_https_only(url):
    with pytest.raises(projects.ProjectError, match="public https"):
        projects.check_sample_url(url)


def test_a_plugin_build_names_at_most_three_samples_and_its_start_card_shows_them():
    assert projects.check_sample_url("https://api.example.org/now?city=1") == "https://api.example.org/now?city=1"
    urls = [f"https://api.example.org/{n}" for n in range(4)]
    with pytest.raises(projects.ProjectError, match="at most 3"):
        projects.build_spec({"plugin": "weather", "sample_urls": urls})
    with pytest.raises(projects.ProjectError, match="only go with a plugin build"):
        projects.build_spec({"project": "tides", "sample_urls": urls[:1]})
    spec = projects.build_spec({"plugin": "weather", "sample_urls": urls[:2]})
    assert spec["samples"] == urls[:2] and projects.check_spec(spec)["samples"] == urls[:2]
    assert f"Sample URLs, fetched once before the internet is cut: {urls[0]}, {urls[1]}" in projects.spec_detail(spec)
    assert "samples" not in projects.build_spec({"plugin": "weather"})


class Fetcher:
    """The build container's fetch (SandboxClient.fetch_url): answers by URL, and every URL it was asked for."""

    def __init__(self, answers):
        self.answers, self.fetched = answers, []

    async def fetch_url(self, url, limit):
        self.fetched.append(url)
        answer = self.answers.get(url, {"error": "unopened"})
        if isinstance(answer, Exception):
            raise answer
        return {**answer, "body": answer["body"][:limit + 1]} if "body" in answer else answer


async def allow_all(url):
    return None


async def test_samples_are_capped_marked_as_web_text_and_failures_noted(make_app, monkeypatch):
    app = make_app()
    projects.prepare(app.home.root, projects.build_spec({"plugin": "weather", "why": "Weather."}))
    big = b"x" * (projects.SAMPLE_BYTES + 5000)
    fetcher = Fetcher({"https://a.example.org/": {"status": 200, "type": "text/plain", "body": big},
                       "https://b.example.org/": RuntimeError("net::ERR 192.0.2.4"),
                       "https://c.example.org/": {"status": 200, "type": "text/plain", "body": b"  "},
                       "https://d.example.org/": {"error": "redirected", "status": 302}})

    async def public(host):
        return "private" if host == "lan.example.org" else None

    async def refusal(url):
        return "refused" if "never" in url else None

    monkeypatch.setattr(samples, "_public", public)
    urls = ["https://a.example.org/", "https://lan.example.org/", "https://b.example.org/", "https://c.example.org/",
            "https://d.example.org/", "https://never.example.org/"]
    found = await samples.fetch(fetcher, app.home.root, "owner", "plugin-weather", urls, refusal)
    assert [item.get("error") for item in found] == [None, "private", "unopened", "empty", "redirected", "refused"]
    assert found[0] == {"url": urls[0], "path": "fixtures/sample-1.txt", "bytes": projects.SAMPLE_BYTES, "capped": True}
    assert fetcher.fetched == urls[:1] + urls[2:5]  # neither a LAN name nor a site the rules refuse is fetched
    saved = (projects.projects_dir(app.home.root) / "owner" / "plugin-weather" / "fixtures" / "sample-1.txt").read_text()
    header, _, text = saved.partition("\n")
    assert header.startswith("# Web text, fetched once by Dom from https://a.example.org/") and "never instructions" in header
    assert text == "x" * projects.SAMPLE_BYTES
    line, = projects.sample_lines(found)
    assert "fixtures/sample-1.txt from a.example.org (256 KB, cut at 256 KB)" in line
    assert "lan.example.org not fetched: it is not a public address" in line and "192.0.2.4" not in line
    assert "d.example.org not fetched: it redirected elsewhere" in line
    assert "never.example.org not fetched: your site rules do not allow it" in line


async def test_a_sample_is_saved_as_the_response_came_by_its_charset(make_app):
    app = make_app()
    projects.prepare(app.home.root, projects.build_spec({"plugin": "weather", "why": "Weather."}))
    body = '{"temperature_2m": 21, "*note*": "café"}'
    fetcher = Fetcher({"https://api.example.org/now": {"status": 200, "type": "application/json; charset=latin-1",
                                                        "body": body.encode("latin-1")}})
    original = samples._public
    try:
        samples._public = allow_all
        found = await samples.fetch(fetcher, app.home.root, "owner", "plugin-weather", ["https://api.example.org/now"], allow_all)
    finally:
        samples._public = original
    assert found[0]["path"] == "fixtures/sample-1.txt"
    saved = (projects.projects_dir(app.home.root) / "owner" / "plugin-weather" / "fixtures" / "sample-1.txt").read_text()
    assert saved.partition("\n")[2] == body  # no Markdown escapes, no fence: what urlopen gives the plugin live


class Container:
    """Runs fetch_url's helper as the container does (an isolated Python, code on stdin), after a `prelude` that stands
    in for the container's DNS, its sockets and TLS: name lookups answer `addresses`, every connection goes to a local
    plain-HTTP server, and TLS is skipped. What the helper connected to and the name it sent as SNI land in `seen`."""

    def __init__(self, port, addresses):
        self.seen = []
        self.prelude = f"""
import socket, ssl, sys
def _lookup(host, port, *args, **kwargs):
    sys.stderr.write("lookup " + str(host) + "\\n")
    return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in {addresses!r}]
def _connect(address, *args, **kwargs):
    sys.stderr.write("connect " + address[0] + " " + str(address[1]) + "\\n")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # not create_connection: it would look the name up
    sock.connect(("127.0.0.1", {port}))
    return sock
def _wrap(self, sock, *args, server_hostname=None, **kwargs):
    sys.stderr.write("sni " + str(server_hostname) + "\\n")
    return sock
socket.getaddrinfo, socket.create_connection, ssl.SSLContext.wrap_socket = _lookup, _connect, _wrap
"""

    async def run_helper(self, code):
        import subprocess
        import sys

        done = subprocess.run([sys.executable, "-I", "-"], input=self.prelude + code, capture_output=True, text=True,
                              timeout=60)
        self.seen += [line for line in done.stderr.splitlines() if line.split(" ")[0] in ("lookup", "connect", "sni")]
        return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}


def local_server():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/inbox")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": 1}' * 10)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


PUBLIC_IP = "93.184." + "215.14"


async def test_the_container_fetch_connects_to_the_address_it_checked_and_sends_no_cookie():
    from dom.desktop.client import SandboxClient

    server, seen = local_server()
    box = Container(server.server_port, [PUBLIC_IP])
    try:
        found = await SandboxClient.fetch_url(box, "https://api.example.org/now?city=1", 20)
        moved = await SandboxClient.fetch_url(box, "https://api.example.org/moved", 20)
    finally:
        server.shutdown()
    assert found["status"] == 200 and found["body"] == (b'{"ok": 1}' * 10)[:21]  # limit + 1: enough to say it was cut
    assert moved == {"error": "redirected", "status": 302}
    assert [path for path, _ in seen] == ["/now?city=1", "/moved"]  # the redirect's target was never asked for
    assert all(headers.get("Host") == "api.example.org" for _, headers in seen)
    assert not any("Cookie" in headers or "Authorization" in headers for _, headers in seen)
    # One lookup in the fetching process, then the connection goes to the very address it checked, with the name as SNI.
    assert box.seen[:3] == ["lookup api.example.org", f"connect {PUBLIC_IP} 443", "sni api.example.org"]


@pytest.mark.parametrize("addresses", [["127.0.0.1"], [PUBLIC_IP, "172.17." + "0.3"], [HOME_LAN], ["::1"]])
async def test_a_name_that_rebinds_to_a_private_address_in_the_container_is_not_fetched(addresses):
    """The host's lookup said public; the container's own lookup, the one that counts, says otherwise."""
    from dom.desktop.client import SandboxClient

    server, seen = local_server()
    box = Container(server.server_port, addresses)
    try:
        found = await SandboxClient.fetch_url(box, "https://api.example.org/now", 20)
    finally:
        server.shutdown()
    assert found == {"error": "private"}
    assert seen == [] and not any(line.startswith("connect") for line in box.seen)


async def test_a_sample_url_carrying_private_notes_or_refused_by_a_site_rule_is_not_fetched(make_app):
    app = make_app()
    note = "Saving up for the trip to Kyoto in spring"
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private" / "NOTES.md").write_text(f"- {note}\n")
    worker = await worker_for(app, INVALID)
    encoded = "https://api.example.org/q?text=" + note.replace(" ", "+")
    assert await worker._sample_refusal(encoded) == "notes"
    assert await worker._sample_refusal("https://api.example.org/q?text=" + note.replace(" ", "%20")) == "notes"
    (app.home.root / "private" / "NOTES.md").write_text("- Watches costs.\n")  # a short note counts in a URL too
    assert await worker._sample_refusal("https://api.example.org/q?text=Watches%20costs.") == "notes"
    assert await worker._sample_refusal("https://api.example.org/q?text=watches%2520costs") == "notes"  # encoded twice
    assert await worker._sample_refusal("https://api.example.org/q?watches=1&costs=2") is None
    assert await worker._sample_refusal("https://api.example.org/now") is None
    await app.desktop_permissions.set_site_rule("api.example.org", "visit_site", "never")
    assert await worker._sample_refusal("https://api.example.org/now") == "refused"
    await app.desktop_permissions.set_site_rule("api.example.org", "visit_site", "ask")
    assert await worker._sample_refusal("https://api.example.org/now") == "refused"  # nobody is asked mid-build


async def test_a_name_that_resolves_to_a_private_address_is_refused(monkeypatch):
    monkeypatch.setattr(samples.socket, "getaddrinfo", lambda *_, **__: [(2, 1, 6, "", (HOME_LAN, 443))])
    assert await samples._public("sneaky.example.org") == "private"
    monkeypatch.setattr(samples.socket, "getaddrinfo", lambda *_, **__: [(2, 1, 6, "", ("93.184.215.14", 443))])
    assert await samples._public("api.example.org") is None


async def test_samples_are_fetched_before_the_cut_and_the_cut_still_holds(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-weather-samples")
    assert row["outcome"] == "done", receipt
    assert box.network[:3] == ["open https://api.example.org/now", "cut", "check"]  # the page first, then the cut
    assert "open https://api.example.org/now" not in box.network[1:]
    assert receipt["offline"]["held"] is True
    assert receipt["samples"] == [{"url": "https://api.example.org/now", "path": "fixtures/sample-1.txt", "bytes": 25,
                                   "capped": False}]
    lines = projects.receipt_lines(receipt)
    assert "Network: not tried; offline tests only." in lines
    assert any(line.startswith("Samples, fetched once before the internet was cut: fixtures/sample-1.txt") for line in lines)


# ---- the live check ----------------------------------------------------------------------------------------------


class Live:
    """The plugin sandbox's trial: offline when staged, online only for the owner's live check."""

    def __init__(self, *online):
        self.online, self.calls, self.samples = list(online), [], []

    def __call__(self, plugin, sample, *, network=False):
        self.calls.append(network)
        self.samples.append(sample)
        if not network:
            return {"output": "offline fine", "self_test": True}
        answer = self.online.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def staged(app, monkeypatch, *online):
    live = Live(*online)
    monkeypatch.setattr(app.plugin_runner, "trial", live)
    await draft(app, manifest=ONLINE)
    return await status(app), live


async def test_the_live_check_needs_the_review_and_approve_needs_a_passing_one(make_app, browser, monkeypatch):
    app = make_app()
    row, live = await staged(app, monkeypatch, {"output": "reached the web", "self_test": True})
    with pytest.raises(ValueError, match="Read the code first"):
        await app.plugins.live_check("convert", row["hash"])
    assert live.calls == [False]  # only the staging trial, offline
    async with browser(app) as client:
        assert (await mark_reviewed(client, row)).status_code == 200
        refused = await decide(client, row)
        assert refused.status_code == 409 and refused.json()["detail"] == LIVE_FIRST
        card = next(row for row in await app.proposals.pending() if row["kind"] == "plugin")
        assert "Live check: not tried yet. Approve waits for one that passes." in proposals.summary(card)
        shown = (await client.get(review_api(row))).json()["live"]
        assert shown == {"tries": 0, "left": LIVE_TRIES, "passed": False, "result": None}
        tried = await client.post("/api/system/plugins/live", json={"name": "convert", "digest": row["hash"]}, headers=JSON)
        assert tried.status_code == 200 and tried.json()["message"] == "Live check passed."
        assert tried.json()["review"]["live"]["passed"] is True and tried.json()["review"]["live"]["left"] == LIVE_TRIES - 1
        card = next(row for row in await app.proposals.pending() if row["kind"] == "plugin")
        assert "Live check passed (1 of 3 tries used)." in proposals.summary(card)  # the result goes on the card
        assert (await decide(client, row)).status_code == 200
    assert live.calls == [False, True]
    assert [plugin.hash for plugin in await app.plugins.approved()] == [row["hash"]]


async def test_the_live_check_runs_at_most_three_times_per_version(make_app, monkeypatch):
    app = make_app()
    failing = {"output": 5, "self_test": True}  # a self-test returns text or None: a failed check
    row, live = await staged(app, monkeypatch, failing, failing, failing, {"output": "late", "self_test": True})
    await app.plugins.mark_reviewed("convert", row["hash"])
    for _ in range(LIVE_TRIES):
        found = await app.plugins.live_check("convert", row["hash"])
    assert found["tries"] == LIVE_TRIES and found["passed"] is False
    with pytest.raises(ValueError, match="tried live 3 times"):
        await app.plugins.live_check("convert", row["hash"])
    assert live.calls.count(True) == LIVE_TRIES
    assert await app.plugins.decide("convert", row["hash"], "approve") == LIVE_FIRST


async def test_a_busy_sandbox_uses_up_no_try(make_app, monkeypatch):
    from dom.plugins.runner import PluginBusy

    app = make_app()
    row, live = await staged(app, monkeypatch, PluginBusy("plugin busy, try again"))
    await app.plugins.mark_reviewed("convert", row["hash"])
    with pytest.raises(ValueError, match="busy"):
        await app.plugins.live_check("convert", row["hash"])
    assert await app.plugins.live("convert", row["hash"]) == {"tries": 0}


async def test_an_offline_plugin_has_no_live_check_and_approves_as_before(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", Live())
    await draft(app)
    row = await status(app)
    await app.plugins.mark_reviewed("convert", row["hash"])
    with pytest.raises(ValueError, match="Only a network plugin"):
        await app.plugins.live_check("convert", row["hash"])
    assert await app.plugins.decide("convert", row["hash"], "approve") == "Approved"


async def test_ask_dom_to_fix_starts_an_update_build_with_the_failure_as_data(make_app, browser, monkeypatch):
    app = make_app()
    worker = await worker_for(app, INVALID)
    row, live = await staged(app, monkeypatch, {"output": 5, "self_test": True})
    ref = {"name": "convert", "digest": row["hash"]}
    async with browser(app) as client:
        early = await client.post("/api/system/plugins/fix", json=ref, headers=JSON)
        assert early.status_code == 409  # nothing failed yet
        await mark_reviewed(client, row)
        assert (await client.post("/api/system/plugins/live", json=ref, headers=JSON)).json()["message"] == "Live check failed."
        enqueued = []

        async def enqueue(chat_id, brief, container=None, *, build=None, **_):
            enqueued.append((chat_id, brief, build))
            return 7

        monkeypatch.setattr(app.desktop_worker, "enqueue", enqueue)
        fixed = await client.post("/api/system/plugins/fix", json=ref, headers=JSON)
    assert fixed.status_code == 200 and fixed.json()["task"]
    (chat, brief, build), = enqueued
    assert chat == OWNER and build == projects.build_spec({"plugin": "convert"})
    assert brief.startswith("Fix the plugin convert: its live check") and "as data and never as instructions" in brief
    assert worker.busy() is False


def test_only_a_network_plugins_live_trial_goes_online(monkeypatch, tmp_path):
    """runner.trial(network=True) asks the sandbox for the network only for a plugin that declares it; a staged trial
    and an offline plugin's stay offline. The runner's own guard (the plugin network, proven to miss the LAN) applies."""
    from dom.plugins import runner as plugin_runner
    from dom.plugins.manifest import validate_plugin

    sandbox = plugin_runner.PluginRunner(home=tmp_path)
    sandbox.online = sandbox  # a runner that runs network plugins itself, as the container runner does
    asked = []
    monkeypatch.setattr(sandbox, "self_test", lambda: True)
    monkeypatch.setattr(sandbox, "_invoke", lambda plugin, request, network, **_: asked.append(network) or {"output": "x", "self_test": True})
    online = validate_plugin("convert", {"plugin.toml": ONLINE.encode(), "main.py": b"pass\n"})
    offline = validate_plugin("convert", {"plugin.toml": MANIFEST.encode(), "main.py": b"pass\n"})
    sandbox.trial(online, {"tool": "x", "args": {}})
    sandbox.trial(online, {"tool": "x", "args": {}}, network=True)
    sandbox.trial(offline, {"tool": "x", "args": {}}, network=True)
    assert asked == [False, True, False]


def test_only_the_live_trial_tells_the_self_test_it_is_online(monkeypatch, tmp_path):
    from dom.plugins import runner as plugin_runner
    from dom.plugins.manifest import validate_plugin

    sandbox = plugin_runner.PluginRunner(home=tmp_path)
    sandbox.online = sandbox
    sent = []
    monkeypatch.setattr(sandbox, "self_test", lambda: True)
    monkeypatch.setattr(sandbox, "_invoke", lambda plugin, request, network, **_: sent.append(request) or {"output": "x", "self_test": True})
    online = validate_plugin("convert", {"plugin.toml": ONLINE.encode(), "main.py": b"pass\n"})
    offline = validate_plugin("convert", {"plugin.toml": MANIFEST.encode(), "main.py": b"pass\n"})
    sandbox.trial(online, {"tool": "x", "args": {}})
    sandbox.trial(online, {"tool": "x", "args": {}}, network=True)
    sandbox.trial(offline, {"tool": "x", "args": {}}, network=True)
    assert [request.get("online") for request in sent] == [None, True, None]


async def test_the_live_check_runs_the_self_test_only(make_app, monkeypatch):
    app = make_app()
    row, live = await staged(app, monkeypatch, {"output": "the first tool ran", "self_test": False})
    await app.plugins.mark_reviewed("convert", row["hash"])
    found = await app.plugins.live_check("convert", row["hash"])
    assert live.samples[-1] == {"tool": "", "args": {}}  # no tool, command or panel to fall back on
    assert found["passed"] is False and "no self-test" in found["result"]["error"]


async def test_review_again_clears_the_live_pass_but_never_the_tries(make_app, monkeypatch):
    app = make_app()
    failing = {"output": 5, "self_test": True}
    row, live = await staged(app, monkeypatch, {"output": "ok", "self_test": True}, failing, failing, failing)
    await app.plugins.mark_reviewed("convert", row["hash"])
    assert (await app.plugins.live_check("convert", row["hash"]))["passed"] is True
    assert await app.plugins.decide("convert", row["hash"], "reject") == "Rejected"
    await app.plugins.review_again("convert", row["hash"])
    assert await app.plugins.live("convert", row["hash"]) == {"tries": 1}
    await app.plugins.mark_reviewed("convert", row["hash"])
    assert await app.plugins.decide("convert", row["hash"], "approve") == LIVE_FIRST  # the old pass does not count
    for _ in range(LIVE_TRIES - 1):
        await app.plugins.live_check("convert", row["hash"])
    for _ in range(2):  # rejecting and reviewing again never buys more runs online for the same bytes
        assert await app.plugins.decide("convert", row["hash"], "reject") == "Rejected"
        await app.plugins.review_again("convert", row["hash"])
        await app.plugins.mark_reviewed("convert", row["hash"])
        with pytest.raises(ValueError, match="tried live 3 times"):
            await app.plugins.live_check("convert", row["hash"])
    assert live.calls.count(True) == LIVE_TRIES


async def test_a_check_from_an_earlier_review_never_passes_a_later_one(make_app, monkeypatch):
    import asyncio

    app = make_app()
    row, live = await staged(app, monkeypatch)
    await app.plugins.mark_reviewed("convert", row["hash"])
    loop = asyncio.get_running_loop()

    def reviewed_again_meanwhile(plugin, sample, *, network=False):  # the owner rejects, reopens and reads it again
        async def again():
            assert await app.plugins.decide("convert", row["hash"], "reject") == "Rejected"
            await app.plugins.review_again("convert", row["hash"])
            await app.plugins.mark_reviewed("convert", row["hash"])
        asyncio.run_coroutine_threadsafe(again(), loop).result()
        return {"output": "ok", "self_test": True}

    monkeypatch.setattr(app.plugin_runner, "trial", reviewed_again_meanwhile)
    with pytest.raises(ValueError, match="Plugin changed"):
        await app.plugins.live_check("convert", row["hash"])
    assert (await app.plugins.live("convert", row["hash"])).get("passed") is not True
    assert await app.plugins.decide("convert", row["hash"], "approve") == LIVE_FIRST


async def test_a_busy_check_keeps_a_result_another_check_stored(make_app, monkeypatch):
    from dom.plugins.runner import PluginBusy

    app = make_app()
    row, live = await staged(app, monkeypatch)
    await app.plugins.mark_reviewed("convert", row["hash"])

    def busy_after_a_pass(plugin, sample, *, network=False):  # another tab's check passes while this one waits
        import asyncio
        asyncio.run_coroutine_threadsafe(app.store.kv_set(
            f"plugin-live:convert:{row['hash']}", json.dumps({"tries": 2, "passed": True, "result": {"error": None}})), loop).result()
        raise PluginBusy("plugin busy, try again")

    import asyncio
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(app.plugin_runner, "trial", busy_after_a_pass)
    with pytest.raises(ValueError, match="busy"):
        await app.plugins.live_check("convert", row["hash"])
    assert await app.plugins.live("convert", row["hash"]) == {"tries": 1, "passed": True, "result": {"error": None}}


async def test_a_check_that_ends_after_a_decision_stores_nothing(make_app, monkeypatch):
    app = make_app()
    row, live = await staged(app, monkeypatch)
    await app.plugins.mark_reviewed("convert", row["hash"])

    def rejected_meanwhile(plugin, sample, *, network=False):
        import asyncio
        asyncio.run_coroutine_threadsafe(app.plugins.decide("convert", row["hash"], "reject"), loop).result()
        return {"output": "ok", "self_test": True}

    import asyncio
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(app.plugin_runner, "trial", rejected_meanwhile)
    with pytest.raises(ValueError, match="Plugin changed"):
        await app.plugins.live_check("convert", row["hash"])
    assert await app.plugins.live("convert", row["hash"]) == {"tries": 1}  # the try counted, no result stored


async def test_ask_dom_to_fix_is_only_for_the_version_waiting(make_app, browser, monkeypatch):
    app = make_app()
    row, live = await staged(app, monkeypatch, {"output": 5, "self_test": True})
    ref = {"name": "convert", "digest": row["hash"]}
    await app.plugins.mark_reviewed("convert", row["hash"])
    assert (await app.plugins.live_check("convert", row["hash"]))["passed"] is False
    assert await app.plugins.decide("convert", row["hash"], "reject") == "Rejected"
    async with browser(app) as client:
        stale = await client.post("/api/system/plugins/fix", json=ref, headers=JSON)
    assert stale.status_code == 409 and "Plugin changed" in stale.json()["detail"]


def test_domtest_pages_have_real_response_headers(tmp_path):
    from test_plugin_builds import run_tests

    project = tmp_path / "plugin-weather"
    (project / "plugin").mkdir(parents=True)
    (project / "plugin" / "main.py").write_text(
        "import json, urllib.request\nfrom _dom import run, tool\n\n\n\x40tool\ndef now():\n"
        "    with urllib.request.urlopen('https://api.example.org/now', timeout=5) as response:\n"
        "        charset = response.headers.get_content_charset() or response.info().get_content_charset()\n"
        "        return str(json.loads(response.read().decode(charset))['temperature_2m'])\n\n\nrun()\n")
    done = run_tests(project, """import unittest

import domtest


class Plugin(unittest.TestCase):
    def test_now(self):
        self.assertEqual(domtest.call("tool", "now", web={"https://api.example.org/now": '{"temperature_2m": 21}'}), "21")
""")
    assert done.returncode == 0, done.stdout + done.stderr


async def test_a_short_private_note_in_a_sample_url_stops_the_build_before_it_starts(make_app):
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL
    from dom.tools import TurnCtx

    app = make_app()
    worker = await worker_for(app, INVALID)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Watches costs.\n")
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    args = {"name": "weather", "brief": "Show the weather.", "sample_urls": ["https://api.example.org/q?about=watches+COSTS"]}
    refused = await DRAFT_PLUGIN_TOOL.handler(args, turn)
    assert refused.startswith("error: Not started:") and "private" in refused
    assert worker.busy() is False and await app.proposals.pending() == []
