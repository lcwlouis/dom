"""Optional contract check on an existing AIO Sandbox."""

import json
import os
import re
from uuid import uuid4

import httpx
import pytest

from dom.desktop.client import SandboxClient


async def _verify_contract(client: SandboxClient) -> None:
    await client.navigate("data:text/html,%3Ch1%3EDom%20desktop%3C/h1%3E")
    assert "Dom desktop" in str(await client.markdown())
    result = await client.run_python("print(6 * 7)")
    assert set(result) == {"exit_code", "stdout", "stderr"}
    assert result["exit_code"] == 0
    assert result["stdout"].strip() == "42"
    assert (await client.bash("printf hello"))["stdout"].strip() == "hello"
    path = f"/tmp/dom-desktop-test-{uuid4().hex}.txt"
    try:
        await client.write_file(path, "desktop test")
        assert (await client.read_file(path))["content"].strip() == "desktop test"
    finally:
        await client.bash(f"rm -f {path}")


async def test_aio_sandbox_contract():
    url = os.environ.get("DOM_SANDBOX_URL")
    if not url:
        pytest.skip("DOM_SANDBOX_URL is not set")
    async with httpx.AsyncClient() as http:
        await _verify_contract(SandboxClient(url, None, http))


async def test_aio_sandbox_contract_offline():
    files: dict[str, str] = {}
    navigated: list[str] = []
    removed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if path == "/v1/browser/page/navigate":
            navigated.append(body["url"])
            return httpx.Response(200, json={"success": True, "data": {"url": body["url"]}})
        if path == "/v1/browser/page/markdown":
            return httpx.Response(200, json={"success": True, "data": {"markdown": "# Dom desktop"}})
        if path == "/v1/file/write":
            files[body["file"]] = body["content"]
            return httpx.Response(200, json={"success": True, "data": None})
        if path == "/v1/file/read":
            return httpx.Response(200, json={"success": True, "data": {"content": files[body["file"]]}})
        if path == "/v1/bash/exec":
            cmd = body["command"]
            if match := re.search(r"python3 (/tmp/[0-9a-f]{32}\.py)$", cmd):
                assert files.pop(match.group(1)) == "print(6 * 7)"
                return httpx.Response(200, json={"success": True, "data": {"exit_code": 0, "stdout": "42\n", "stderr": ""}})
            if cmd == "printf hello":
                return httpx.Response(200, json={"success": True, "data": {"exit_code": 0, "stdout": "hello", "stderr": ""}})
            if cmd.startswith("rm -f /tmp/dom-desktop-test-"):
                target = cmd.removeprefix("rm -f ")
                removed.append(target)
                files.pop(target, None)
                return httpx.Response(200, json={"success": True, "data": {"exit_code": 0, "stdout": "", "stderr": ""}})
        raise AssertionError(f"unexpected sandbox request: {request.method} {path} {body}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await _verify_contract(SandboxClient("https://sandbox.example.org", None, http))
    assert navigated == ["data:text/html,%3Ch1%3EDom%20desktop%3C/h1%3E"]
    assert len(removed) == 1
    assert files == {}
