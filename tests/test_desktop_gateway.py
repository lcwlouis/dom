"""The desktop's API gateway asks for the key on every request (issue #233).

The sandbox image's nginx let two kinds of request skip `SANDBOX_API_KEY`: a Host of `<port>-<anything>`, routed to that
port inside the container (8081 is the image's trusted internal server, so `Host: 8081-x` ran shell commands), and a GET
whose URI ended in .json, .js, .png and the like. Dom mounts its own copies of the two nginx files over the image's, and
checks every container it starts, and every keyed remote one it uses, before using it.

The live test at the end runs throwaway containers of the real image; set DOM_LIVE_GATEWAY=1 to run it.
"""

import asyncio
import os
import re
import secrets
import subprocess
import tomllib
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from dom.desktop.client import GATEWAY_OPEN, GATEWAY_PROBES, SandboxClient, SandboxError
from dom.desktop.sandbox import GATEWAY, GATEWAY_FILES, GATEWAY_MOUNTS, LocalSandbox, RemoteSandbox
from test_desktop_sandbox import FakeDocker, Process, local_config

ROOT = Path(__file__).resolve().parents[1]
OK = {"success": True, "data": None}


def without_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0].rstrip() for line in text.splitlines() if line.split("#", 1)[0].strip())


def test_the_auth_server_asks_for_the_key_on_every_request_but_ping():
    text = without_comments((GATEWAY / "nginx-server-with-auth.conf").read_text())
    [block] = re.findall(r'map "\$request_method:\$request_uri" \$target_workflow \{(.*?)\}', text, re.S)
    assert [line.strip() for line in block.strip().splitlines()] == [
        "default @proxy_with_auth;", '"GET:/v1/ping" @proxy_without_auth;',
    ]
    # The rest is the image's own gateway: every request goes through the map, and the keyed path through the check.
    assert 'try_files "" $target_workflow;' in text and "auth_request /_auth_handler;" in text
    assert "listen ${PUBLIC_LISTEN_IPV4}:${PUBLIC_PORT};" in text and "listen 127.0.0.1:${AUTH_BACKEND_PORT};" in text
    assert "server_name" not in text  # one server on the public port, so it is the one every Host reaches


def test_the_host_name_port_routing_server_is_gone():
    assert without_comments((GATEWAY / "nginx-server-port-proxy.conf.template").read_text()) == ""


def test_both_files_are_mounted_read_only_over_the_images_and_packaged():
    assert GATEWAY_MOUNTS == tuple(
        arg for name in GATEWAY_FILES for arg in ("-v", f"{GATEWAY / name}:/opt/gem/{name}:ro")
    )
    assert all((GATEWAY / name).is_file() for name in GATEWAY_FILES)
    package_data = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["dom"]
    assert "desktop/gateway/*" in package_data


def fake_api(open_to: str | None = None, *, status: int = 200):
    """A sandbox API that wants the key, except for the one bypass named by `open_to`, which answers `status`."""
    seen = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.url.query.decode(), request.headers.get("host")))
        keyed = request.headers.get("authorization") == "Bearer secret-key"
        bypass = {
            "nokey": True,
            "host": request.headers.get("host", "").startswith("8081-"),
            "suffix": request.url.query.decode().endswith(".json"),
        }.get(open_to or "", False)
        if keyed:
            return httpx.Response(200, json=OK)
        return httpx.Response(status, json=OK) if bypass else httpx.Response(401, json={"detail": "unauthorized"})

    return reply, seen


@pytest.mark.real_gateway
@pytest.mark.parametrize(("open_to", "status", "what"), [
    (None, 200, None),
    ("nokey", 200, "a plain request"),
    ("host", 200, "a <port>- host name"),
    ("suffix", 200, "a file-extension suffix"),
    ("host", 502, "a <port>- host name"),  # the route is there, whatever is behind it: fail closed
    ("host", 302, "a <port>- host name"),
])
async def test_gateway_open_names_the_first_request_that_got_past_the_key(open_to, status, what):
    reply, seen = fake_api(open_to, status=status)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await SandboxClient("http://127.0.0.1:18080", "secret-key", http).gateway_open() == what
    assert all(path == "/v1/sandbox" for path, _, _ in seen)  # reads only, and never with the key
    if what is None:
        assert [(query, host) for _, query, host in seen] == [
            ("", "127.0.0.1:18080"), ("", "8081-dom-gateway-check"), ("dom-gateway-check=.json", "127.0.0.1:18080"),
        ]
        assert len(seen) == len(GATEWAY_PROBES)


@pytest.mark.real_gateway
async def test_an_unreachable_gateway_counts_as_open():
    def reply(request):
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await SandboxClient("http://127.0.0.1:18080", "secret-key", http).gateway_open() == "a plain request"


@pytest.mark.real_gateway
@pytest.mark.parametrize("name", ["default", "self-work", "guest", "project-a"])
async def test_a_container_whose_gateway_skips_the_key_is_removed_before_use(tmp_path, monkeypatch, name):
    monkeypatch.setattr("dom.desktop.sandbox.secrets.token_urlsafe", lambda _: "secret-key")
    docker = FakeDocker()
    reply, seen = fake_api("host")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http, name=name)
        try:
            with pytest.raises(SandboxError) as raised:
                await sandbox.ensure_running()
            assert str(raised.value) == GATEWAY_OPEN.format(what="a <port>- host name")
            assert sandbox.status() == "error" and sandbox.client is None
            assert docker.calls[-2:] == [("docker", "stop", sandbox.container), ("docker", "rm", sandbox.container)]
            assert "/v1/browser/tabs" not in [path for path, _, _ in seen]  # nothing used it
        finally:
            await sandbox.close()


@pytest.mark.real_gateway
async def test_a_container_whose_gateway_asks_for_the_key_starts(tmp_path, monkeypatch):
    monkeypatch.setattr("dom.desktop.sandbox.secrets.token_urlsafe", lambda _: "secret-key")
    reply, seen = fake_api()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path), run=FakeDocker(), http=http)
        assert await sandbox.ensure_running() is sandbox.client
        assert sandbox.status() == "ready"
        assert [path for path, _, _ in seen][-1] == "/v1/browser/tabs"
        await sandbox.close()


class ExitingDocker(FakeDocker):
    """The container's entrypoint gives up at once, as it would on nginx files it cannot use."""

    async def __call__(self, *args, **kwargs):
        if args[1] == "container" and self.started():
            self.calls.append(args)
            self.environments.append(kwargs.get("env"))
            return Process(0, b"false")
        return await super().__call__(*args, **kwargs)


async def test_a_container_that_stops_while_starting_says_so(tmp_path):
    docker = ExitingDocker()

    async def reply(request):
        raise httpx.ConnectError("nothing listens")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path, start_timeout_seconds=0.05), run=docker, http=http)
        try:
            with pytest.raises(SandboxError, match="stopped while starting.*API gateway files"):
                await asyncio.wait_for(sandbox.ensure_running(), timeout=5)
            assert sandbox.status() == "error" and sandbox.client is None
            assert ("docker", "rm", "dom-desktop") in docker.calls
        finally:
            await sandbox.close()


@pytest.mark.real_gateway
async def test_a_keyed_remote_sandbox_whose_gateway_skips_the_key_is_refused():
    reply, _ = fake_api("suffix")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = RemoteSandbox("https://example.org", "secret-key", http=http, isolation_confirmed=True)
        with pytest.raises(SandboxError, match="file-extension suffix"):
            await sandbox.ensure_running()
        assert sandbox.status() == "error" and sandbox.client is None
        reply, _ = fake_api()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = RemoteSandbox("https://example.org", "secret-key", http=http, isolation_confirmed=True)
        assert await sandbox.ensure_running() is sandbox.client


@pytest.mark.real_gateway
async def test_a_remote_sandbox_without_a_key_is_not_probed():
    seen = []

    def reply(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=OK)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = RemoteSandbox("https://example.org", None, http=http, isolation_confirmed=True)
        assert await sandbox.ensure_running() is sandbox.client
    assert seen == ["/v1/sandbox"]


# ---- live: throwaway containers of the real image --------------------------------------------------------------

IMAGE = os.environ.get("DOM_LIVE_GATEWAY_IMAGE", "ghcr.io/agent-infra/sandbox:latest")


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=120)


def start(name: str, network: str, key: str, *mounts: str) -> int:
    docker(
        "run", "-d", "--name", name, "--pull=never", "--network", network, "-p", "127.0.0.1::8080", "--shm-size", "1g",
        "-e", f"SANDBOX_API_KEY={key}", "-e", "DISABLE_CODE_SERVER=true", "-e", "DISABLE_NODEJS_REPL=true",
        "-e", "DISABLE_MCP_BROWSER=true", "-e", "DISABLE_JUPYTER=true", *mounts, IMAGE,
    )
    return int(docker("port", name, "8080/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1])


async def ready(client: SandboxClient) -> None:
    async with asyncio.timeout(300):
        while True:
            try:
                await client.health()
                return
            except SandboxError:
                await asyncio.sleep(1)


@pytest.mark.real_gateway
@pytest.mark.skipif(os.environ.get("DOM_LIVE_GATEWAY") != "1", reason="DOM_LIVE_GATEWAY=1 runs the real image")
async def test_live_the_real_image_with_doms_files_wants_the_key_everywhere():
    tag = secrets.token_hex(4)
    network, fixed, stock = f"dom-gateway-test-{tag}", f"dom-gateway-test-{tag}", f"dom-gateway-test-{tag}-stock"
    key = secrets.token_urlsafe(32)
    docker("network", "create", network)
    try:
        fixed_port = start(fixed, network, key, *GATEWAY_MOUNTS)
        stock_port = start(stock, network, key)
        async with httpx.AsyncClient(trust_env=False) as http:
            client = SandboxClient(f"http://127.0.0.1:{fixed_port}", key, http)
            control = SandboxClient(f"http://127.0.0.1:{stock_port}", key, http)
            await asyncio.gather(ready(client), ready(control))

            # The stock image has the hole, and the check finds it.
            assert await control.gateway_open() == "a <port>- host name"
            hole = await http.post(f"{control.base_url}/v1/shell/exec", json={"command": "id"}, headers={"Host": "8081-x"})
            assert hole.status_code == 200 and "uid=1000(gem)" in hole.text

            # With Dom's files: nothing without the key, through the published port...
            assert await client.gateway_open() is None
            base = client.base_url
            for request in (
                http.post(f"{base}/v1/shell/exec", json={"command": "id"}),
                http.post(f"{base}/v1/shell/exec", json={"command": "id"}, headers={"Host": "8081-x"}),
                http.get(f"{base}/v1/sandbox", headers={"Host": "8091-x"}),
                http.get(f"{base}/v1/file/download?path=/etc/hostname&x=.json"),
                http.get(f"{base}/v1/sandbox?x=.png"),
            ):
                response = await request
                assert response.status_code == 401, response.text
            with pytest.raises(InvalidStatus):  # the shell websocket, too
                async with connect(f"ws://127.0.0.1:{fixed_port}/v1/shell/ws?x=.js", open_timeout=15):
                    pass

            # ...or from another container on the same network, straight to the container's own port.
            curl = docker(
                "run", "--rm", "--pull=never", "--network", network, "--entrypoint", "curl", IMAGE, "-s", "-o",
                "/dev/null", "-w", "%{http_code} ", "-X", "POST", "-H", "Host: 8081-x", "-H", "content-type: application/json",
                "-d", '{"command":"id"}', f"http://{fixed}:8080/v1/shell/exec",
                "--next", "-s", "-o", "/dev/null", "-w", "%{http_code} ", f"http://{fixed}:8080/v1/sandbox?x=.json",
            )
            assert curl.stdout.split() == ["401", "401"]

            # Dom's own client, with the key, still works: the API, the shell and the viewer's websocket.
            assert (await client.bash("id -un"))["stdout"].strip() == "gem"
            async with connect(
                f"ws://127.0.0.1:{fixed_port}/websockify", additional_headers=client.auth_headers(),
                subprotocols=["binary"], open_timeout=30,
            ) as viewer:
                assert (await asyncio.wait_for(viewer.recv(), 30))[:4] == b"RFB "
            with pytest.raises(InvalidStatus):
                async with connect(f"ws://127.0.0.1:{fixed_port}/websockify", subprotocols=["binary"], open_timeout=15):
                    pass
    finally:
        docker("rm", "-f", fixed, stock, check=False)
        docker("network", "rm", network, check=False)
