import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from dom import cli
from dom.config import Config, load_config
from dom.home import init_home

TOKEN = "test-token-" + "a" * 32
ORIGIN = "https://dashboard.example.org"
POST_HEADERS = {"Origin": ORIGIN, "Content-Type": "application/json"}
ISSUER = "https://example-team.cloudflareaccess.com"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def built_page(tmp_path_factory, monkeypatch):
    """/app is the authenticated page these tests knock on; serve a stand-in so they pass without a dashboard build."""
    from dom.web import api

    page = tmp_path_factory.mktemp("app") / "index.html"
    page.write_text("<!doctype html>")
    monkeypatch.setattr(api, "APP_INDEX", page)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("dom.web.auth.monotonic", clock)
    return clock


@pytest.fixture
def web_config(tmp_path):
    init_home(tmp_path)
    config_file = tmp_path / "config.toml"
    assert not load_config(tmp_path).web.enabled
    config_file.write_text(config_file.read_text().replace("[web]\nenabled = false", "[web]\nenabled = true"))
    return load_config(tmp_path)


@pytest.fixture
def access_keys():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    def make(kid):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        jwk.update(kid=kid, use="sig", alg="RS256")
        return key, jwk

    return make("first"), make("second")


async def test_access_jwt_validation_and_key_rotation(tmp_path, access_keys, clock):
    import jwt

    from dom.web.app import create_app
    from dom.web.auth import Auth

    (key, jwk), (next_key, next_jwk) = access_keys
    issuer = "https://example-team.cloudflareaccess.com"
    config = Config(
        home=tmp_path, web={"enabled": True, "access_team": "example-team", "access_aud": "example-audience"},
    )
    calls = []

    async def jwks(url):
        calls.append(url)
        return {"keys": [jwk] if len(calls) == 1 else [jwk, next_jwk]}

    claims = {"aud": "example-audience", "iss": issuer, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}

    def header(signing_key=key, kid="first", **overrides):
        return {"Cf-Access-Jwt-Assertion": jwt.encode(claims | overrides, signing_key, "RS256", headers={"kid": kid})}

    web = create_app(SimpleNamespace(owner_id=None), Auth(config, jwks))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
        assert (await client.get("/app", headers=header())).status_code == 200
        for invalid in (
            {}, header(aud="other"), header(exp=0), header(next_key), header(iss=ORIGIN), header(exp=None),
        ):
            assert (await client.get("/app", headers=invalid)).status_code == 403
        assert len(calls) == 1
        clock.now += 61
        assert (await client.get("/app", headers=header(next_key, "second"))).status_code == 200
    assert calls == [f"{issuer}/cdn-cgi/access/certs"] * 2


async def test_dev_token_and_security_headers(tmp_path, monkeypatch):
    from dom.web.app import create_app
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    config = Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})
    web = create_app(SimpleNamespace(owner_id=None), Auth(config))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
        for header, expected in (("Bearer incorrect", 403), (f"Bearer {TOKEN}", 200)):
            response = await client.get("/app", headers={"Authorization": header})
            assert response.status_code == expected
            assert "default-src 'self'" in response.headers["Content-Security-Policy"]
            assert "'unsafe-inline'" not in response.headers["Content-Security-Policy"]
            assert response.headers["X-Frame-Options"] == "DENY"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert response.headers["Cache-Control"] == "no-store"


async def test_auth_required_before_dom_starts(web_config, monkeypatch):
    monkeypatch.setattr(cli, "Bot", lambda **kwargs: pytest.fail("must refuse before starting Telegram"))
    with pytest.raises(SystemExit, match="auth"):
        await cli.run(web_config.home)


@pytest.mark.parametrize("web", [
    {}, {"access_team": "example-team"}, {"access_aud": "example-audience"},
    {"dev_token_env": "DOM_MISSING_TEST_TOKEN"},
])
def test_incomplete_auth_refused(tmp_path, web, monkeypatch):
    from dom.web.auth import Auth

    monkeypatch.delenv("DOM_MISSING_TEST_TOKEN", raising=False)
    with pytest.raises(ValueError, match="auth"):
        Auth(Config(home=tmp_path, web=web))


async def test_post_requires_a_json_body_and_same_origin(tmp_path, monkeypatch):
    from dom.web.app import create_app
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    config = Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})
    web = create_app(SimpleNamespace(owner_id=None), Auth(config))
    path = "/api/permissions"  # a JSON write; with no owner yet it answers 409 once the request is let in

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url=ORIGIN,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as client:
        assert (await client.post(path, content="{}", headers=POST_HEADERS)).status_code == 409
        for invalid in (
            {}, {"Origin": ORIGIN}, {"Content-Type": "application/json"},
            {"Referer": f"{ORIGIN}/app", "Content-Type": "application/json"},  # a Referer is not an Origin
            POST_HEADERS | {"Origin": "http://dashboard.example.org"},
            POST_HEADERS | {"Origin": f"{ORIGIN}:8443"},
            POST_HEADERS | {"Origin": f"{ORIGIN}.example.org", "Referer": f"{ORIGIN}/app"},
            POST_HEADERS | {"Origin": "null", "Referer": f"{ORIGIN}/app"},
            POST_HEADERS | {"Content-Type": "application/x-www-form-urlencoded"},
            {"HX-Request": "true", "Origin": ORIGIN},  # the old htmx header no longer opens anything
        ):
            assert (await client.post(path, content="{}", headers=invalid)).status_code == 403
        assert (await client.put(path, content="{}", headers=POST_HEADERS)).status_code == 403
        assert (await client.post("/settings", content="{}", headers=POST_HEADERS)).status_code == 403  # not a JSON write


async def test_only_a_lapsed_sign_in_carries_the_expired_marker(tmp_path, monkeypatch):
    """The dashboard clears its private screens on `X-Dom-Session: expired` alone. Every other refusal (a wrong origin or
    fetch site, a missing JSON body, a route's own 403) is one request refused, so it must not carry it."""
    from dom.web.app import create_app
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    config = Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})
    web = create_app(SimpleNamespace(owner_id=None), Auth(config))
    path = "/api/permissions"
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
        for response in (
            await client.get("/api/shell"),  # no credentials
            await client.get("/api/shell", headers={"Authorization": "Bearer incorrect"}),
            await client.post(path, content="{}", headers=POST_HEADERS),  # signed out, otherwise a valid write
        ):
            assert response.status_code == 403
            assert response.headers["X-Dom-Session"] == "expired"
        for response in (
            await client.get("/api/home", headers={**bearer, "Sec-Fetch-Site": "cross-site"}),  # signed in, wrong site
            await client.post(path, content="{}", headers={**bearer, **POST_HEADERS, "Origin": "http://dashboard.example.org"}),
            await client.post(path, content="{}", headers={**bearer, "Origin": ORIGIN}),  # no JSON content type
            await client.put(path, content="{}", headers={**bearer, **POST_HEADERS}),
        ):
            assert response.status_code == 403
            assert "X-Dom-Session" not in response.headers
        ok = await client.get("/app", headers=bearer)
        assert ok.status_code == 200 and "X-Dom-Session" not in ok.headers
        # the dashboard's fetches send X-Requested-With (Access then answers 401, not a redirect): the middleware ignores it
        ajax = {**bearer, "X-Requested-With": "XMLHttpRequest"}
        assert (await client.get("/api/home", headers={**ajax, "Sec-Fetch-Site": "same-origin"})).status_code != 403
        assert (await client.post(path, content="{}", headers={**ajax, **POST_HEADERS})).status_code == 409


# --- JWKS refresh policy -------------------------------------------------------------------------


def access_dashboard(tmp_path, jwks):
    from dom.web.app import create_app
    from dom.web.auth import Auth

    config = Config(
        home=tmp_path, web={"enabled": True, "access_team": "example-team", "access_aud": "example-audience"},
    )
    web = create_app(SimpleNamespace(owner_id=None), Auth(config, jwks))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN)


def assertion(key, kid, **claims):
    import jwt

    payload = {
        "aud": "example-audience", "iss": ISSUER, "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    } | claims
    return {"Cf-Access-Jwt-Assertion": jwt.encode(payload, key, "RS256", headers={"kid": kid})}


async def test_unknown_kids_fetch_once_per_minute(tmp_path, access_keys, clock):
    (key, jwk), _ = access_keys
    calls = []

    async def jwks(url):
        calls.append(url)
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        for number in range(5):
            assert (await client.get("/app", headers=assertion(key, f"junk-{number}"))).status_code == 403
        assert len(calls) == 1
        clock.now += 61
        assert (await client.get("/app", headers=assertion(key, "junk-later"))).status_code == 403
        assert len(calls) == 2


async def test_concurrent_requests_share_one_refresh(tmp_path, access_keys, clock):
    (key, jwk), _ = access_keys
    calls = []
    gate = asyncio.Event()

    async def jwks(url):
        calls.append(url)
        await gate.wait()
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        requests = [asyncio.create_task(client.get("/app", headers=assertion(key, "first"))) for _ in range(5)]
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()
        assert [response.status_code for response in await asyncio.gather(*requests)] == [200] * 5
    assert len(calls) == 1


async def test_cached_key_is_not_delayed_by_a_stalled_refresh(tmp_path, access_keys, clock):
    (key, jwk), _ = access_keys
    calls = []
    gate = asyncio.Event()

    async def jwks(url):
        calls.append(url)
        if len(calls) > 1:
            await gate.wait()
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 200
        clock.now += 61
        stalled = asyncio.create_task(client.get("/app", headers=assertion(key, "unknown")))
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(calls) == 2
        response = await asyncio.wait_for(client.get("/app", headers=assertion(key, "first")), 1)
        assert response.status_code == 200
        gate.set()
        assert (await stalled).status_code == 403


async def test_failed_refresh_is_cached_for_thirty_seconds(tmp_path, access_keys, clock):
    (key, _), _ = access_keys
    calls = []

    async def jwks(url):
        calls.append(url)
        raise httpx.ConnectError("unreachable")

    async with access_dashboard(tmp_path, jwks) as client:
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 503
        clock.now += 10
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 503
        assert len(calls) == 1
        clock.now += 21
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 503
        assert len(calls) == 2


async def test_refresh_gives_up_after_the_timeout(tmp_path, access_keys, clock, monkeypatch):
    (key, _), _ = access_keys
    calls = []
    monkeypatch.setattr("dom.web.auth.FETCH_TIMEOUT", 0.05)

    async def jwks(url):
        calls.append(url)
        await asyncio.Event().wait()

    async with access_dashboard(tmp_path, jwks) as client:
        response = await asyncio.wait_for(client.get("/app", headers=assertion(key, "first")), 2)
        assert response.status_code == 503
        assert len(calls) == 1


async def test_previous_keys_survive_a_failed_refresh_for_a_day(tmp_path, access_keys, clock):
    (key, jwk), _ = access_keys
    calls = []

    async def jwks(url):
        calls.append(url)
        if len(calls) > 1:
            raise httpx.ConnectError("unreachable")
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 200
        clock.now += 3601
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 200
        assert len(calls) == 2
        clock.now += 86400
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 503  # keys too old to trust
        assert len(calls) == 3


@pytest.mark.parametrize("claim", ["iat", "nbf"])
async def test_clock_skew_of_a_minute_is_tolerated(tmp_path, access_keys, claim):
    (key, jwk), _ = access_keys

    async def jwks(url):
        return {"keys": [jwk]}

    now = datetime.now(timezone.utc)
    async with access_dashboard(tmp_path, jwks) as client:
        near = assertion(key, "first", **{claim: now + timedelta(seconds=30)})
        far = assertion(key, "first", **{claim: now + timedelta(seconds=120)})
        assert (await client.get("/app", headers=near)).status_code == 200
        assert (await client.get("/app", headers=far)).status_code == 403


async def test_unreachable_keys_are_not_a_lapsed_sign_in(tmp_path, access_keys, clock):
    """Keys that can't be fetched say nothing about the sign-in: 503 with `X-Dom-Session: unverified`, never the
    expired marker (which would clear the owner's page). A key that is reachable and refuses is the expired case."""
    (key, jwk), _ = access_keys
    reachable = False

    async def jwks(url):
        if not reachable:
            raise httpx.ConnectError("unreachable")
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        down = await client.get("/api/home", headers=assertion(key, "first"))
        assert down.status_code == 503 and down.headers["X-Dom-Session"] == "unverified"
        assert "Cache-Control" in down.headers
        reachable = True
        clock.now += 31
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 200
        # keys are fresh and the assertion is refused: that is "not signed in"
        for headers in (assertion(key, "first", exp=datetime.now(timezone.utc) - timedelta(minutes=5)), assertion(key, "junk"), {}):
            refused = await client.get("/api/home", headers=headers)
            assert refused.status_code == 403 and refused.headers["X-Dom-Session"] == "expired"


# --- dev token hardening -------------------------------------------------------------------------


def test_short_dev_token_refused(tmp_path, monkeypatch):
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN[:31])
    with pytest.raises(ValueError, match="at least 32"):
        Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"}))
    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN[:32])
    Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"}))


def test_dev_token_and_access_are_exclusive(tmp_path, monkeypatch):
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    for access in ({"access_team": "example-team"}, {"access_team": "example-team", "access_aud": "example-audience"}):
        with pytest.raises(ValueError, match="dev_token_env"):
            Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"} | access))


@pytest.mark.parametrize("bind", ["0.0.0.0", "192.0.2.1", "::", "", "dashboard.example.org"])
def test_dev_token_refused_off_loopback(tmp_path, monkeypatch, bind):
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    with pytest.raises(ValueError, match="web.bind"):
        Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN", "bind": bind}))


@pytest.mark.parametrize("bind", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
def test_dev_token_allowed_on_loopback(tmp_path, monkeypatch, bind):
    from dom.web.auth import Auth

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN", "bind": bind}))


def test_access_may_bind_off_loopback(tmp_path):
    from dom.web.auth import Auth

    Auth(Config(home=tmp_path, web={"bind": "192.0.2.1", "access_team": "example-team", "access_aud": "x"}))


# --- optional identity check ---------------------------------------------------------------------


@pytest.mark.parametrize("claims,expected", [
    ({"email": "owner@example.org"}, 200),
    ({"email": "Owner@Example.ORG"}, 200),
    ({"email": "other@example.org"}, 403),
    ({"email": "owner@example.org.evil.example.net"}, 403),
    ({"email": ["owner@example.org"]}, 403),
    ({}, 403),
])
async def test_access_emails_restrict_the_verified_identity(tmp_path, access_keys, claims, expected):
    from dom.web.app import create_app
    from dom.web.auth import Auth

    (key, jwk), _ = access_keys

    async def jwks(url):
        return {"keys": [jwk]}

    config = Config(home=tmp_path, web={
        "access_team": "example-team", "access_aud": "example-audience",
        "access_emails": [" OWNER@example.org ", "second@example.org"],
    })
    web = create_app(SimpleNamespace(owner_id=None), Auth(config, jwks))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
        assert (await client.get("/app", headers=assertion(key, "first", **claims))).status_code == expected


async def test_any_admitted_user_passes_without_access_emails(tmp_path, access_keys):
    (key, jwk), _ = access_keys

    async def jwks(url):
        return {"keys": [jwk]}

    async with access_dashboard(tmp_path, jwks) as client:
        assert (await client.get("/app", headers=assertion(key, "first"))).status_code == 200
        assert (await client.get("/app", headers=assertion(key, "first", email="anyone@example.org"))).status_code == 200


def test_blank_access_email_refused(tmp_path):
    from dom.web.auth import Auth

    with pytest.raises(ValueError, match="access_emails"):
        Auth(Config(home=tmp_path, web={"access_team": "example-team", "access_aud": "x", "access_emails": [""]}))


async def test_google_callback_skips_identity_only_on_a_token_only_dashboard(tmp_path, monkeypatch, access_keys):
    import jwt

    from dom.google import CALLBACK_PATH
    from dom.web.app import create_app
    from dom.web.auth import Auth

    (key, jwk), _ = access_keys

    async def jwks(url):
        return {"keys": [jwk]}

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    token_only = create_app(SimpleNamespace(owner_id=None), Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})))
    access = create_app(SimpleNamespace(owner_id=None), Auth(Config(
        home=tmp_path, web={"enabled": True, "access_team": "example-team", "access_aud": "example-audience"},
    ), jwks))
    assertion = jwt.encode(
        {"aud": "example-audience", "iss": ISSUER, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        key, "RS256", headers={"kid": "first"},
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=token_only, raise_app_exceptions=False), base_url=ORIGIN) as client:
        assert (await client.get(CALLBACK_PATH)).status_code != 403  # reaches the route, which checks the state cookie
        assert (await client.post(CALLBACK_PATH)).status_code == 403
        assert (await client.get("/app")).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=access, raise_app_exceptions=False), base_url=ORIGIN) as client:
        assert (await client.get(CALLBACK_PATH)).status_code == 403
        assert (await client.get(CALLBACK_PATH, headers={"Cf-Access-Jwt-Assertion": assertion})).status_code != 403
