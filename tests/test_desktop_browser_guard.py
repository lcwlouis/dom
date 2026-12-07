"""A web page in the desktop's own browser reaches none of the image's keyless loopback services (issue #237).

Inside the container, 127.0.0.1:8081 and :8091 run shell commands with no key and reflect any Origin in CORS; 6080
bridges a websocket to the VNC server, which has no password; 9222 is the browser's debugging port. Dom mounts a
read-only Chromium policy (Local Network Access blocked for every site, navigation to those ports blocked on any host)
and passes two Chromium switches, then checks each container it starts from a page in its own browser.

The live test at the end runs throwaway containers of the real image; set DOM_LIVE_GATEWAY=1 to run it.
"""

import asyncio
import json
import os
import secrets
import tomllib
from pathlib import Path

import httpx
import pytest

from dom.desktop.client import BROWSER_CHECK_PAGE, BROWSER_OPEN, KEYLESS_PORTS, SandboxClient, SandboxError
from dom.desktop.sandbox import (
    BROWSER_ARGS, BROWSER_POLICY, BROWSER_POLICY_MOUNT, CAPABILITY_ARGS, GATEWAY_MOUNTS, SECCOMP_PROFILE, LocalSandbox,
)
from test_desktop_gateway import IMAGE, docker, ready, start
from test_desktop_sandbox import FakeDocker, local_config

ROOT = Path(__file__).resolve().parents[1]
# The image's own policy files (image 1.11.0, /etc/browser/policies/managed, which /etc/chromium links to). Chromium
# gives a policy set in more than one file to the last file in name order.
IMAGE_POLICY_FILES = ("dns_over_https.json", "file_selection_dialogs.json", "policies.json", "url_filter.json")


def test_the_policy_blocks_local_network_access_and_the_keyless_ports_on_any_host():
    policy = json.loads(BROWSER_POLICY.read_text())
    assert policy == {
        "LocalNetworkAccessBlockedForUrls": ["*"],
        "LocalNetworkAccessAllowedForUrls": [],  # the image fills this from an environment variable
        # file:// pages are local to Chromium, so Local Network Access does not stop them; Dom never opens one.
        "URLBlocklist": [*(f"*:{port}" for port in KEYLESS_PORTS), "file://*"],
        "URLAllowlist": [],  # the image's url_filter.json is writable by the desktop's user
    }


def test_the_policy_is_mounted_read_only_where_chromium_reads_it_and_wins_and_is_packaged():
    [flag, mount] = BROWSER_POLICY_MOUNT
    source, target, mode = mount.split(":")
    assert flag == "-v" and source == str(BROWSER_POLICY) and mode == "ro"
    folder, name = target.rsplit("/", 1)
    assert folder == "/etc/chromium/policies/managed"
    assert all(name > other for other in IMAGE_POLICY_FILES)
    package_data = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["dom"]
    assert "desktop/browser-policy.json" in package_data


def test_the_switches_check_websockets_and_make_the_api_port_public():
    assert BROWSER_ARGS.split() == [
        "--enable-features=LocalNetworkAccessChecksWebSockets", "--ip-address-space-overrides=127.0.0.1:8080=public",
    ]
    assert BROWSER_CHECK_PAGE.startswith("http://127.0.0.1:8080/")


def fake_browser(*, reached=(), loads: int | None = None, tab=None, tab_status=200):
    """A sandbox browser API. The check's page reaches `reached`; navigation to port `loads` opens it as a page."""
    seen = []
    href = ["about:blank"]

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret-key"
        path, body = request.url.path, json.loads(request.content or b"null")
        seen.append((request.method, path, body))
        if path == "/v1/browser/tabs" and request.method == "POST":
            href[0] = body["url"]
            data = {"index": 3} if tab is None else tab
            return httpx.Response(tab_status, json={"success": tab_status == 200, "message": "no tab", "data": data})
        if path == "/v1/browser/page/navigate":
            if loads is not None and body["url"] == f"http://127.0.0.1:{loads}/":
                href[0] = body["url"]
                return httpx.Response(200, json={"success": True, "data": {"url": body["url"]}})
            href[0] = "chrome-error://chromewebdata/"
            return httpx.Response(200, json={"success": False, "message": "net::ERR_BLOCKED_BY_ADMINISTRATOR"})
        if path == "/v1/browser/page/evaluate":
            data = href[0] if body["expression"] == "location.href" else (list(reached) if isinstance(reached, tuple) else reached)
            return httpx.Response(200, json={"success": True, "data": data})
        if request.method == "DELETE":
            return httpx.Response(200, json={"success": True, "data": None})
        return httpx.Response(404, json={"detail": "not found"})

    return reply, seen


async def browser_open(reply) -> str | None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        return await SandboxClient("http://127.0.0.1:18080", "secret-key", http).browser_open()


@pytest.mark.real_browser_guard
async def test_a_guarded_browser_passes_and_the_checks_tab_is_closed():
    reply, seen = fake_browser()
    assert await browser_open(reply) is None
    assert seen[0] == ("POST", "/v1/browser/tabs", {"url": BROWSER_CHECK_PAGE})
    assert seen[1][1] == "/v1/browser/page/evaluate" and "fetch(url" in seen[1][2]["expression"]
    navigated = [body["url"] for _, path, body in seen if path == "/v1/browser/page/navigate"]
    assert navigated == [f"http://127.0.0.1:{port}/" for port in KEYLESS_PORTS]
    assert seen[-1] == ("DELETE", "/v1/browser/tabs/3", None)


@pytest.mark.real_browser_guard
@pytest.mark.parametrize(("kwargs", "what"), [
    ({"reached": ("http://127.0.0.1:8091/", "ws://127.0.0.1:6080/")},
     "a web page reached http://127.0.0.1:8091/, ws://127.0.0.1:6080/"),
    ({"reached": "no page"}, f"its page, {BROWSER_CHECK_PAGE}, did not load as a secure page"),
    ({"reached": None}, "its page gave no answer"),
    ({"loads": 8081}, "a web page could open http://127.0.0.1:8081/"),
])
async def test_what_a_page_reached_is_named_and_the_tab_is_still_closed(kwargs, what):
    reply, seen = fake_browser(**kwargs)
    assert await browser_open(reply) == what
    assert seen[-1] == ("DELETE", "/v1/browser/tabs/3", None)


@pytest.mark.real_browser_guard
@pytest.mark.parametrize(("kwargs", "what"), [
    ({"tab_status": 500}, "it could not run (no tab)"),
    ({"tab": {"index": "3"}}, "it could not open its tab"),
])
async def test_a_check_that_cannot_run_fails_closed(kwargs, what):
    reply, seen = fake_browser(**kwargs)
    assert await browser_open(reply) == what
    assert not any(method == "DELETE" for method, _, _ in seen)


@pytest.mark.real_browser_guard
async def test_an_unreachable_api_fails_closed():
    def reply(request):
        raise httpx.ConnectError("refused")

    assert (await browser_open(reply)).startswith("it could not run")


@pytest.mark.parametrize("what", [None, "a web page reached ws://127.0.0.1:6080/"])
async def test_a_container_whose_browser_reaches_a_keyless_port_is_removed_before_use(tmp_path, monkeypatch, what):
    checked = []

    async def open_to(self):
        checked.append(self.base_url)
        return what

    monkeypatch.setattr(SandboxClient, "browser_open", open_to)
    docker = FakeDocker()
    seen = []

    def reply(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"success": True, "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http)
        try:
            if what is None:
                assert await sandbox.ensure_running() is sandbox.client and sandbox.status() == "ready"
            else:
                with pytest.raises(SandboxError) as raised:
                    await sandbox.ensure_running()
                assert str(raised.value) == BROWSER_OPEN.format(what=what)
                assert sandbox.status() == "error" and sandbox.client is None
                assert docker.calls[-2:] == [("docker", "stop", sandbox.container), ("docker", "rm", sandbox.container)]
            assert checked == ["http://127.0.0.1:18080"]
            assert seen == ["/v1/sandbox", "/v1/browser/tabs"]  # the check runs once the browser answers
            [args] = docker.started()
            assert f"BROWSER_EXTRA_ARGS={BROWSER_ARGS}" in args and BROWSER_POLICY_MOUNT[1] in args
        finally:
            await sandbox.close()


@pytest.mark.parametrize(("answers", "ready"), [
    (["it could not run (no tab)", None], True),  # one slow tab costs no restart
    (["it could not run (no tab)", "it could not run (no tab)"], False),
    (["a web page reached ws://127.0.0.1:6080/"], False),  # a hole is never retried
])
async def test_a_check_that_could_not_run_is_tried_once_more_but_a_hole_is_not(tmp_path, monkeypatch, answers, ready):
    left = list(answers)

    async def open_to(self):
        return left.pop(0)

    monkeypatch.setattr(SandboxClient, "browser_open", open_to)

    def reply(request):
        return httpx.Response(200, json={"success": True, "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path), run=FakeDocker(), http=http)
        try:
            if ready:
                await sandbox.ensure_running()
            else:
                with pytest.raises(SandboxError, match="loopback|reach|could not run"):
                    await sandbox.ensure_running()
            assert not left and (sandbox.status() == "ready") is ready
        finally:
            await sandbox.close()


# ---- live: throwaway containers of the real image --------------------------------------------------------------


async def browser_up(client: SandboxClient) -> None:
    async with asyncio.timeout(180):
        while True:
            try:
                await client.browser_tabs()
                return
            except SandboxError:
                await asyncio.sleep(1)


@pytest.mark.real_browser_guard
@pytest.mark.skipif(os.environ.get("DOM_LIVE_GATEWAY") != "1", reason="DOM_LIVE_GATEWAY=1 runs the real image")
async def test_live_the_real_browser_reaches_no_keyless_port():
    tag = secrets.token_hex(4)
    network, guarded, stock = f"dom-browser-test-{tag}", f"dom-browser-test-{tag}", f"dom-browser-test-{tag}-stock"
    key = secrets.token_urlsafe(32)
    docker("network", "create", network)
    try:
        # Chromium needs Dom's seccomp profile to start its sandbox, so both run with Dom's hardening.
        hardening = ("--security-opt", "no-new-privileges", "--security-opt", f"seccomp={SECCOMP_PROFILE}", *CAPABILITY_ARGS)
        guarded_port = start(
            guarded, network, key, *hardening, *GATEWAY_MOUNTS, *BROWSER_POLICY_MOUNT, "-e", f"BROWSER_EXTRA_ARGS={BROWSER_ARGS}",
        )
        stock_port = start(stock, network, key, *hardening, *GATEWAY_MOUNTS)
        async with httpx.AsyncClient(trust_env=False) as http:
            client = SandboxClient(f"http://127.0.0.1:{guarded_port}", key, http)
            control = SandboxClient(f"http://127.0.0.1:{stock_port}", key, http)
            await asyncio.gather(ready(client), ready(control))
            await asyncio.gather(browser_up(client), browser_up(control))

            # The stock image has the hole, and the check finds it: its page runs a shell command through 8091.
            assert "http://127.0.0.1:8091/" in await control.browser_open()
            await control.navigate(BROWSER_CHECK_PAGE)
            ran = await control._eval_raw(
                "fetch('http://127.0.0.1:8091/v1/shell/exec', {method: 'POST', headers: {'content-type': "
                "'application/json'}, body: JSON.stringify({command: 'id -un'})}).then((r) => r.text())", timeout=30,
            )
            assert json.loads(ran)["data"]["output"].strip() == "gem"

            # Dom's container: nothing, and its tab is gone again.
            tabs = await client.browser_tabs()
            assert await client.browser_open() is None
            assert len(await client.browser_tabs()) == len(tabs)

            # Dom's own use still works: tabs, a screenshot, file transfer and the shell.
            assert (await client.screenshot())[:4] == b"\x89PNG"
            await client.upload_file("/tmp/dom-browser-check.txt", b"237")
            assert await client.download_file("/tmp/dom-browser-check.txt") == b"237"
            assert (await client.bash("id -un"))["stdout"].strip() == "gem"
    finally:
        docker("rm", "-f", guarded, stock, check=False)
        docker("network", "rm", network, check=False)
