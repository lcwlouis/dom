"""Today's read-only sources: settings, the fixed GET requests, what is shown and what is never repeated."""

import asyncio
import json
import ssl
from types import SimpleNamespace

import httpx
import pytest

from dom import today_services
from dom.config import KNOWN_SECRETS, Config
from dom.secrets import requestable_env_vars, reserved_env_vars

GITHUB_TOKEN = "fictional-github-token-value"
HA_TOKEN = "fictional-home-assistant-token"
PVE_TOKEN = "dom@pve!today=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
ENV = {
    "DOM_TODAY_GITHUB_TOKEN": GITHUB_TOKEN,
    "DOM_TODAY_HA_URL": "https://ha.example.com:8123/",
    "DOM_TODAY_HA_TOKEN": HA_TOKEN,
    "DOM_TODAY_HA_ENTITIES": "sensor.kitchen_temperature, binary_sensor.washer_problem",
    "DOM_TODAY_PVE_URL": "https://pve.example.com:8006",
    "DOM_TODAY_PVE_TOKEN": PVE_TOKEN,
}
NAMES = (*ENV, "DOM_TODAY_HA_CA_FILE", "DOM_TODAY_PVE_CA_FILE")


@pytest.fixture
def app(tmp_path, monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    write_env(tmp_path, ENV)
    return SimpleNamespace(config=Config(home=tmp_path))


def write_env(home, values):
    (home / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))


def serve(monkeypatch, handler):
    requests = []

    def handle(request):
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(today_services, "_transport", lambda context: httpx.MockTransport(handle))
    return requests


def issue(number, kind="issues", title="Fix the fictional kettle", updated="2026-01-02T03:04:05Z", **extra):
    return {
        "html_url": f"https://github.com/example/kettle/{kind}/{number}", "number": number, "title": title,
        "updated_at": updated, **extra,
    }


def github_handler(reviews=(), issues=(), pulls=()):
    def handle(request):
        query = request.url.params["q"]
        found = reviews if "review-requested" in query else issues if "is:issue" in query else pulls
        return httpx.Response(200, json={"total_count": len(found), "incomplete_results": False, "items": list(found)})

    return handle


def sensor(entity, state, **attributes):
    return {"entity_id": entity, "state": state, "attributes": attributes, "last_changed": "2026-01-02T03:04:05+00:00"}


def ha_handler(states):
    def handle(request):
        entity = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json=states[entity]) if entity in states else httpx.Response(404)

    return handle


HEALTHY_HA = {
    "sensor.kitchen_temperature": sensor(
        "sensor.kitchen_temperature", "21.456", friendly_name="Kitchen", unit_of_measurement="°C", secret="never shown"),
    "binary_sensor.washer_problem": sensor(
        "binary_sensor.washer_problem", "on", friendly_name="Washer", device_class="problem"),
}


def pve_handler(resources, cluster=({"type": "cluster", "quorate": 1, "name": "hidden-cluster"},)):
    def handle(request):
        rows = cluster if request.url.path.endswith("/status") else resources
        return httpx.Response(200, json={"data": list(rows)})

    return handle


def node(name, status="online", **extra):
    return {"type": "node", "id": f"node/{name}", "node": name, "status": status, "uptime": 90000, **extra}


def guest(vmid, status="running", **extra):
    return {"type": "qemu", "id": f"qemu/{vmid}", "name": "hidden-guest", "status": status, "uptime": 7200, **extra}


def assert_contract(result):
    assert set(result) == {"status", "detail", "items"}
    assert result["status"] in ("ok", "partial", "disconnected", "failed")
    assert len(result["items"]) <= 8
    for item in result["items"]:
        assert set(item) == {"id", "title", "detail", "at", "end", "all_day", "href", "state"}
        assert item["state"] in ("overdue", "now", "upcoming", "normal", "attention")


# ---- Settings -----------------------------------------------------------------------------------------------------


async def test_status_is_local_only(app, monkeypatch):
    def no_network(context):
        raise AssertionError("status must not open a transport")

    monkeypatch.setattr(today_services, "_transport", no_network)
    for key in today_services.KEYS:
        assert await today_services.status(app, key) == {"configured": True, "detail": "Set up."}
    (app.config.home / ".env").write_text("")
    for key in today_services.KEYS:
        found = await today_services.status(app, key)
        assert found["configured"] is False and "DOM_TODAY_" in found["detail"]
        assert (await today_services.read(app, key))["status"] == "disconnected"
    with pytest.raises(KeyError):
        await today_services.status(app, "other")


@pytest.mark.parametrize("url", [
    "http://ha.example.com:8123", "https://user:pass@ha.example.com", "https://ha.example.com/api",
    "https://ha.example.com?x=1", "https://ha.example.com#x", "ftp://ha.example.com", "https://", "ha.example.com",
    "https://ha.example.com:99999", "https://ha.example.com\\@b.example.com", "https://ha%2eexample.com",
])
async def test_only_a_bare_https_origin_is_accepted(app, url):
    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_URL": url, "DOM_TODAY_PVE_URL": url})
    for key in ("home_assistant", "proxmox"):
        found = await today_services.status(app, key)
        assert found["configured"] is False
        assert "example" not in found["detail"]


@pytest.mark.parametrize("entities", [
    "person.alex", "device_tracker.phone", "camera.door", "alarm_control_panel.home", "light.hall",
    "sensor.phone_geocoded_location", "sensor.phone_wifi_bssid", "sensor.router_ip", "sensor.phone_next_alarm",
    "sensor.a/../../config", "sensor.ok,sensor.UPPER", ",".join(f"sensor.s{n}" for n in range(9)), " , ",
])
async def test_entities_outside_the_allowed_sensors_are_refused(app, entities):
    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_ENTITIES": entities})
    found = await today_services.status(app, "home_assistant")
    assert found["configured"] is False
    assert "sensor." not in found["detail"] and "person." not in found["detail"]


async def test_tokens_with_the_wrong_shape_are_refused_without_echo(app):
    write_env(app.config.home, {**ENV, "DOM_TODAY_GITHUB_TOKEN": "two words", "DOM_TODAY_PVE_TOKEN": "root-password"})
    for key in ("github", "proxmox"):
        found = await today_services.status(app, key)
        assert found["configured"] is False
        assert "two words" not in found["detail"] and "root-password" not in found["detail"]


async def test_ambient_credentials_are_never_used(app, monkeypatch):
    write_env(app.config.home, {})
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "HASS_TOKEN", "PVE_TOKEN"):
        monkeypatch.setenv(name, "ambient-token-value")
    requests = serve(monkeypatch, lambda request: httpx.Response(200, json={}))
    for key in today_services.KEYS:
        assert (await today_services.read(app, key))["status"] == "disconnected"
    assert not requests


def test_tokens_are_secrets_and_every_setting_is_reserved(app):
    tokens = {"DOM_TODAY_GITHUB_TOKEN", "DOM_TODAY_HA_TOKEN", "DOM_TODAY_PVE_TOKEN"}
    assert tokens <= set(KNOWN_SECRETS) <= app.config.secret_names()
    assert set(NAMES) <= reserved_env_vars(app.config)
    assert not set(NAMES) & requestable_env_vars(app.config)


async def test_ca_file_replaces_the_public_authorities(app, monkeypatch):
    seen = {}
    real = ssl.create_default_context

    def create(cafile=None):
        seen["cafile"] = cafile
        return real()

    monkeypatch.setattr(today_services.ssl, "create_default_context", create)
    write_env(app.config.home, {**ENV, "DOM_TODAY_PVE_CA_FILE": "pve-ca.pem"})
    context = today_services._settings(app.config, "proxmox").context
    assert seen["cafile"] == str(app.config.home / "pve-ca.pem")
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    monkeypatch.setattr(today_services.ssl, "create_default_context", real)
    found = await today_services.status(app, "proxmox")  # no such file
    assert found["configured"] is False and "pve-ca" not in found["detail"]


def test_the_client_ignores_proxies_and_redirects(app, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.com")
    client = today_services._client(today_services._settings(app.config, "github"), {})
    assert client.follow_redirects is False and client.trust_env is False and not client._mounts
    assert GITHUB_TOKEN not in repr(today_services._settings(app.config, "github"))


# ---- Failures -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("response, status, words", [
    (httpx.Response(401, json={"message": "leak-me"}), "disconnected", "rejected the token"),
    (httpx.Response(403, json={"message": "leak-me"}), "disconnected", ""),
    (httpx.Response(429), "failed", "limiting"),
    (httpx.Response(302, headers={"location": "https://other.example.com/leak-me"}), "failed", "redirect"),
    (httpx.Response(500, text="leak-me"), "failed", "error"),
    (httpx.Response(200, text="<html>leak-me</html>"), "failed", "couldn't use"),
    (httpx.Response(200, content=b"x" * (today_services.MAX_BYTES + 1)), "failed", "couldn't use"),
    (httpx.Response(200, content=b"leak-me", headers={"content-encoding": "br"}), "failed", "couldn't use"),
])
async def test_failures_are_plain_and_quote_nothing(app, monkeypatch, response, status, words):
    for key in today_services.KEYS:
        requests = serve(monkeypatch, lambda request: httpx.Response(
            response.status_code, headers=response.headers, content=response.content))
        result = await today_services.read(app, key)
        assert_contract(result)
        assert result["status"] == status and words in result["detail"] and not result["items"]
        assert "leak-me" not in json.dumps(result) and "example.com" not in result["detail"]
        assert all(request.url.host != "other.example.com" for request in requests)


@pytest.mark.parametrize("error, words", [
    (httpx.ConnectTimeout("secret-host"), "in time"),
    (httpx.ConnectError("secret-host refused"), "reach"),
    (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] secret-host"), "certificate"),
    (RuntimeError("secret-host"), "couldn't read"),
])
async def test_transport_errors_are_not_repeated(app, monkeypatch, caplog, error, words):
    def handle(request):
        raise error

    serve(monkeypatch, handle)
    for key in today_services.KEYS:
        result = await today_services.read(app, key)
        assert result["status"] == "failed" and words in result["detail"]
        assert "secret-host" not in result["detail"]
    assert "secret-host" not in caplog.text


async def test_a_source_has_an_overall_deadline(app, monkeypatch):
    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    monkeypatch.setattr(today_services, "DEADLINE", 0.05)
    monkeypatch.setattr(today_services, "_transport", lambda context: httpx.MockTransport(slow))
    result = await today_services.read(app, "github")
    assert result == {"status": "failed", "detail": "GitHub didn't answer in time.", "items": []}


# ---- GitHub -------------------------------------------------------------------------------------------------------


async def test_github_reads_reviews_and_assigned_work(app, monkeypatch):
    requests = serve(monkeypatch, github_handler(
        reviews=[issue(1, "pull", draft=True)],
        issues=[issue(2, updated="2026-01-01T00:00:00Z", body="never shown")],
        pulls=[issue(3, "pull", updated="2026-02-01T00:00:00Z"), issue(1, "pull")],
    ))
    result = await today_services.read(app, "github")
    assert_contract(result)
    assert result["status"] == "ok" and result["detail"] == "1 review request, 3 assigned."
    assert [(item["detail"], item["state"]) for item in result["items"]] == [
        ("Review requested (draft) · example/kettle#1", "attention"),
        ("Assigned pull request · example/kettle#3", "normal"),
        ("Assigned issue · example/kettle#2", "normal"),
    ]
    assert result["items"][0]["href"] == "https://github.com/example/kettle/pull/1"
    assert result["items"][0]["at"] is None and "never shown" not in json.dumps(result)
    assert len(requests) == 3
    for request in requests:
        assert request.method == "GET" and request.url.host == "api.github.com" and request.url.path == "/search/issues"
        assert request.headers["authorization"] == f"Bearer {GITHUB_TOKEN}"
        assert request.url.params["per_page"] == "8" and "is:open" in request.url.params["q"]
    assert [item["id"] for item in (await today_services.read(app, "github"))["items"]] == [
        item["id"] for item in result["items"]]


async def test_github_keeps_room_for_assigned_work_and_caps_rows(app, monkeypatch):
    serve(monkeypatch, github_handler(
        reviews=[issue(n, "pull") for n in range(1, 9)], issues=[issue(n) for n in range(20, 24)]))
    result = await today_services.read(app, "github")
    assert_contract(result)
    assert [item["state"] for item in result["items"]] == ["attention"] * 5 + ["normal"] * 3
    assert result["detail"] == "8 review requests, 4 assigned. Showing 8."


async def test_github_drops_unsafe_links_and_masks_secrets(app, monkeypatch):
    unsafe = [
        {**issue(1), "html_url": link} for link in (
            "https://github.com.example.com/example/kettle/issues/1", "javascript:alert(1)",
            "https://github.com/example/kettle/issues/1?token=x", "https://github.com/example/../issues/1",
            "https://github.com/example/kettle/settings/1", "https://github.com/example/kettle/issues/2", None)
    ]
    serve(monkeypatch, github_handler(issues=[*unsafe, issue(9, title=f"Rotate {GITHUB_TOKEN}\n‮ now")]))
    result = await today_services.read(app, "github")
    assert result["status"] == "partial" and len(result["items"]) == 1
    assert result["items"][0]["title"] == "Rotate [redacted] now"


async def test_github_one_failed_search_is_partial(app, monkeypatch):
    def handle(request):
        if "is:issue" in request.url.params["q"]:
            return httpx.Response(500)
        return github_handler(reviews=[issue(1, "pull")])(request)

    serve(monkeypatch, handle)
    result = await today_services.read(app, "github")
    assert result["status"] == "partial" and len(result["items"]) == 1


# ---- Home Assistant -----------------------------------------------------------------------------------------------


async def test_home_assistant_reads_only_the_listed_sensors(app, monkeypatch):
    requests = serve(monkeypatch, ha_handler(HEALTHY_HA))
    result = await today_services.read(app, "home_assistant")
    assert_contract(result)
    assert result["status"] == "ok" and result["detail"] == "2 sensors."
    assert [(item["title"], item["detail"], item["state"]) for item in result["items"]] == [
        ("Kitchen", "21.46°C", "normal"), ("Washer", "Problem", "attention")]
    assert [(request.method, request.url.host, request.url.path) for request in requests] == [
        ("GET", "ha.example.com", "/api/states/sensor.kitchen_temperature"),
        ("GET", "ha.example.com", "/api/states/binary_sensor.washer_problem"),
    ]
    assert requests[0].headers["authorization"] == f"Bearer {HA_TOKEN}"
    text = json.dumps(result)
    assert "kitchen_temperature" not in text and "never shown" not in text


@pytest.mark.parametrize("state, attributes, shown", [
    ("unavailable", {}, "Unavailable"),
    ("charging", {}, "Charging"),
    ("192.0.2.7", {}, "Reading not shown"),
    ("12 Example Street", {}, "Reading not shown"),
    ("50", {"unit_of_measurement": "%"}, "50%"),
    ("5", {"unit_of_measurement": "at 192.0.2.7"}, "5"),
])
async def test_home_assistant_states_are_narrow(app, monkeypatch, state, attributes, shown):
    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_ENTITIES": "sensor.one"})
    name = "Plug 192.0.2.7 aa:bb:cc:dd:ee:ff 2001:db8::1 at 10:30"
    serve(monkeypatch, ha_handler({"sensor.one": sensor("sensor.one", state, friendly_name=name, **attributes)}))
    item = (await today_services.read(app, "home_assistant"))["items"][0]
    assert item["detail"] == shown and item["title"] == "Plug [hidden] [hidden] [hidden] at 10:30"


async def test_home_assistant_leaves_out_places_and_missing_sensors(app, monkeypatch):
    serve(monkeypatch, ha_handler({
        "sensor.kitchen_temperature": sensor("sensor.kitchen_temperature", "home", latitude=1.5, longitude=2.5)}))
    result = await today_services.read(app, "home_assistant")
    assert result["status"] == "failed" and not result["items"]
    assert "1 listed sensor not found." in result["detail"] and "place or presence" in result["detail"]
    serve(monkeypatch, ha_handler({"binary_sensor.washer_problem": HEALTHY_HA["binary_sensor.washer_problem"]}))
    result = await today_services.read(app, "home_assistant")
    assert result["status"] == "partial" and len(result["items"]) == 1


async def test_home_assistant_stops_after_a_rejected_token(app, monkeypatch):
    requests = serve(monkeypatch, lambda request: httpx.Response(401))
    assert (await today_services.read(app, "home_assistant"))["status"] == "disconnected"
    assert len(requests) == 1


THREE = ("sensor.one", "sensor.two", "sensor.three")


def three_sensors(app, monkeypatch, second):
    """Three listed sensors where only the middle one is answered by `second`."""
    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_ENTITIES": ",".join(THREE)})
    good = ha_handler({entity: sensor(entity, "1", friendly_name=entity[-5:]) for entity in THREE})
    return serve(monkeypatch, lambda request: second(request) if request.url.path.endswith(".two") else good(request))


def raising(error):
    def handle(request):
        raise error

    return handle


@pytest.mark.parametrize("bad", [
    httpx.Response(200, content=b"x" * (today_services.MAX_SENSOR_BYTES + 1)),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json=["not", "a", "state"]),
    httpx.Response(200, json=sensor("sensor.someone_else", "1")),
    httpx.Response(200, json={"entity_id": "sensor.two", "state": 5, "attributes": {}}),
    httpx.Response(200, content=b"x", headers={"content-encoding": "br"}),
    httpx.Response(400), httpx.Response(500),
])
async def test_home_assistant_skips_one_bad_sensor(app, monkeypatch, bad):
    requests = three_sensors(app, monkeypatch, lambda request: httpx.Response(
        bad.status_code, headers=bad.headers, content=bad.content))
    result = await today_services.read(app, "home_assistant")
    assert_contract(result)
    assert result["status"] == "partial" and result["detail"] == "1 listed sensor couldn't be read."
    assert [item["title"] for item in result["items"]] == ["r.one", "three"]
    assert len(requests) == 3


@pytest.mark.parametrize("second, words", [
    (raising(httpx.ConnectError("secret-host")), "reach"),
    (raising(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")), "certificate"),
    (raising(httpx.ReadTimeout("secret-host")), "in time"),
    (raising(httpx.RemoteProtocolError("secret-host")), "reach"),
    (lambda request: httpx.Response(502), "error"),
    (lambda request: httpx.Response(503), "error"),
    (lambda request: httpx.Response(429), "limiting"),
    (lambda request: httpx.Response(301), "redirect"),
])
async def test_home_assistant_stops_on_a_host_failure_and_keeps_rows(app, monkeypatch, second, words):
    requests = three_sensors(app, monkeypatch, second)
    result = await today_services.read(app, "home_assistant")
    assert result["status"] == "partial" and words in result["detail"] and "secret-host" not in result["detail"]
    assert [item["title"] for item in result["items"]] == ["r.one"]
    assert len(requests) == 2


@pytest.mark.parametrize("code", [401, 403])
async def test_home_assistant_drops_rows_when_the_token_is_rejected(app, monkeypatch, code):
    requests = three_sensors(app, monkeypatch, lambda request: httpx.Response(code))
    result = await today_services.read(app, "home_assistant")
    assert result["status"] == "disconnected" and not result["items"]
    assert len(requests) == 2


async def test_home_assistant_keeps_rows_when_the_time_runs_out(app, monkeypatch):
    async def handle(request):
        if not request.url.path.endswith(".one"):
            await asyncio.sleep(30)
        return ha_handler({"sensor.one": sensor("sensor.one", "1", friendly_name="First")})(request)

    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_ENTITIES": ",".join(THREE)})
    monkeypatch.setattr(today_services, "DEADLINE", 1.0)
    monkeypatch.setattr(today_services, "_transport", lambda context: httpx.MockTransport(handle))
    result = await today_services.read(app, "home_assistant")
    assert result["status"] == "partial" and result["detail"] == "Home Assistant didn't answer in time."
    assert [item["title"] for item in result["items"]] == ["First"]


async def test_home_assistant_does_not_swallow_cancellation(app, monkeypatch):
    waiting = asyncio.Event()

    async def handle(request):
        if request.url.path.endswith(".one"):
            return httpx.Response(200, json=sensor("sensor.one", "1"))
        waiting.set()
        await asyncio.sleep(30)

    write_env(app.config.home, {**ENV, "DOM_TODAY_HA_ENTITIES": ",".join(THREE)})
    monkeypatch.setattr(today_services, "_transport", lambda context: httpx.MockTransport(handle))
    task = asyncio.create_task(today_services.read(app, "home_assistant"))
    await asyncio.wait_for(waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class Revoked(Exception):
    pass


@pytest.mark.parametrize("error", [Revoked(), TimeoutError()])
async def test_the_sensor_loop_lets_the_callers_refusal_through(app, monkeypatch, error):
    requests = three_sensors(app, monkeypatch, raising(error))
    settings = today_services._settings(app.config, "home_assistant")
    async with today_services._client(settings, {}) as client:
        with pytest.raises(type(error)):
            await today_services._home_assistant(client, settings)
    assert len(requests) == 2


# ---- Proxmox ------------------------------------------------------------------------------------------------------


async def test_proxmox_reports_counts_without_names(app, monkeypatch):
    requests = serve(monkeypatch, pve_handler([
        node("hidden-one"), guest(100), guest(101, "stopped"), guest(102, "stopped", template=1),
        {"type": "storage", "id": "storage/hidden-one/local", "storage": "local", "status": "available"},
    ]))
    result = await today_services.read(app, "proxmox")
    assert_contract(result)
    assert result["status"] == "ok" and result["detail"] == "Healthy."
    assert [(item["title"], item["detail"]) for item in result["items"]] == [
        ("No issues found", "Nodes, guests and storage look healthy"),
        ("Nodes", "1 of 1 online · shortest uptime 1d 1h"),
        ("Guests", "1 of 2 running · 1 stopped · shortest uptime 2h 0m"),
        ("Storage", "1 of 1 available"),
    ]
    assert "hidden" not in json.dumps(result)
    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", "/api2/json/cluster/status"), ("GET", "/api2/json/cluster/resources")]
    assert requests[0].headers["authorization"] == f"PVEAPIToken={PVE_TOKEN}"


async def test_proxmox_counts_issues(app, monkeypatch):
    serve(monkeypatch, pve_handler(
        [node("a"), node("b", "offline"), guest(100, "unknown"), guest(101, hastate="error"),
         {"type": "storage", "id": "storage/a/backup", "storage": "backup", "shared": 1, "status": "unknown"},
         {"type": "storage", "id": "storage/b/backup", "storage": "backup", "shared": 1, "status": "unknown"}],
        cluster=[{"type": "cluster", "quorate": 0}],
    ))
    result = await today_services.read(app, "proxmox")
    assert result["detail"] == "5 issues."
    assert result["items"][0]["state"] == "attention"
    assert result["items"][0]["detail"] == (
        "No quorum, 1 offline, 1 storage unavailable, 1 failed in HA, 1 in an unknown or paused state")


async def test_proxmox_partial_permissions_are_not_reported_as_healthy(app, monkeypatch):
    def forbidden(request):
        return httpx.Response(403)

    serve(monkeypatch, forbidden)
    result = await today_services.read(app, "proxmox")
    assert result["status"] == "disconnected" and "PVEAuditor" in result["detail"]
    serve(monkeypatch, pve_handler([{"type": "node", "id": "node/a", "node": "a", "status": "online"}]))
    assert (await today_services.read(app, "proxmox"))["status"] == "partial"
    serve(monkeypatch, pve_handler([]))
    assert (await today_services.read(app, "proxmox"))["status"] == "failed"
