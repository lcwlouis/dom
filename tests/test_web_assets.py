"""Only successful, signed-in requests for versioned build code and fonts may be cached."""

import asyncio
import gzip

import pytest

from dom.web import api, app
from dom.web.login import SESSION_TTL, StoreSessions
from test_setup_mode import FETCH, JSON_HEADERS, client_for, dashboard, sign_in

JS = "/static/app/assets/index-A1b2_C-3.js"
CSS = "/static/app/assets/style-Xy12aBCd.css"
FONT = "/static/app/assets/geist-latin-ext-wght-normal-DC-KSUi6.woff2"
CODE = b"/* a fictional dashboard */\n" * 200


@pytest.fixture(autouse=True)
def assets(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "STATIC", tmp_path / "static")
    page = tmp_path / "static/app/index.html"
    monkeypatch.setattr(api, "APP_INDEX", page)
    for url in (JS, CSS, "/static/app/assets/main.js", "/static/other/index-A1b2_C-3.js",
                "/static/app/assets/index-A1b2_C-3.js.map", "/static/app/assets/logo-A1b2_C-3.png",
                FONT, "/static/app/assets/plain.woff2"):
        path = tmp_path / url.lstrip("/")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(CODE)
    page.write_text(f'<script src="{JS}"></script>')
    return page


def assert_cacheable(response):
    assert set(response.headers["cache-control"].split(", ")) == {"private", f"max-age={31_536_000}", "immutable"}
    assert "accept-encoding" in response.headers["vary"].lower()
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.parametrize("accept, compressed", [
    ("gzip", True), ("br, GZip; q=0.6", True), ("*", True), ("gzip;q=0, *;q=1", False),
    ("identity", False), ("gzip;q=0.2, identity;q=0.9", False), ("x-gzipped", False),
    ("gzip;q=bad", False), ("", False), (None, False),
])
async def test_encoding_negotiation(make_app, browser, accept, compressed):
    async with browser(make_app()) as client:
        del client.headers["accept-encoding"]
        r = await client.get(JS, headers={"Accept-Encoding": accept} if accept is not None else {})
    assert r.status_code == 200 and r.content == CODE
    assert_cacheable(r)
    assert "javascript" in r.headers["content-type"]
    assert r.headers.get("content-encoding") == ("gzip" if compressed else None)
    assert (int(r.headers["content-length"]) < len(CODE)) == compressed


async def test_head_revalidation_and_ranges(make_app, browser):
    async with browser(make_app()) as client:
        tags = {}
        for encoding in ("gzip", "identity"):
            headers = {"Accept-Encoding": encoding}
            reply = await client.get(CSS, headers=headers)
            assert "text/css" in reply.headers["content-type"] and reply.content == CODE
            head = await client.head(CSS, headers=headers)
            assert_cacheable(head)
            assert not head.content and head.headers["content-length"] == reply.headers["content-length"]
            tags[encoding] = reply.headers["etag"]
            assert head.headers["etag"] == tags[encoding]
            validated = await client.get(CSS, headers={**headers, "If-None-Match": "W/" + tags[encoding]})
            assert validated.status_code == 304 and not validated.content
            assert_cacheable(validated)
        assert tags["gzip"] != tags["identity"]
        other = await client.get(CSS, headers={"Accept-Encoding": "gzip", "If-None-Match": tags["identity"]})
        assert other.status_code == 200 and other.content == CODE
        partial = await client.get(CSS, headers={"Range": "bytes=1-4"})
        assert partial.status_code == 206 and partial.content == CODE[1:5]
        assert partial.headers["cache-control"] == "no-store"
        refused = await client.get(CSS, headers={"Accept-Encoding": "gzip;q=0, identity;q=0"})
        assert refused.status_code == 406 and refused.headers["cache-control"] == "no-store"


async def test_only_versioned_code_is_reused(make_app, browser, assets):
    async with browser(make_app()) as client:
        for url in ("/app", "/api/shell", "/static/app/index.html", "/static/app/assets/main.js",
                    "/static/other/index-A1b2_C-3.js", JS + ".map", "/static/app/assets/logo-A1b2_C-3.png"):
            r = await client.get(url)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", url
            assert "content-encoding" not in r.headers
        assert JS in (await client.get("/app")).text
        old = await client.get(JS)
        replacement = JS.replace("A1b2_C-3", "Zx12w345")
        (assets.parent / "assets" / JS.split("/")[-1]).unlink()
        (assets.parent / "assets" / replacement.split("/")[-1]).write_bytes(b"new version")
        assets.write_text(f'<script src="{replacement}"></script>')
        assert replacement in (await client.get("/app")).text
        r = await client.get(replacement, headers={"If-None-Match": old.headers["etag"]})
        assert r.content == b"new version"
        stale = await client.get(JS)
        assert stale.status_code == 404 and stale.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("expired", [False, True])
async def test_sign_in_logout_and_expiry_still_gate_asset_requests(dashboard, tmp_path, expired):
    dom, auth, web = dashboard
    now = 1000
    auth.sessions = StoreSessions(dom.store, auth.dev_token, clock=lambda: now)
    async with client_for(web) as client:
        assert (await client.get(JS)).status_code == 403
        assert (await sign_in(client, tmp_path)).status_code == 200
        first = await client.get(JS, headers=FETCH)
        assert first.status_code == 200
        assert_cacheable(first)
        if expired:
            now += SESSION_TTL + 1
        else:
            assert (await client.post("/api/logout", json={}, headers=JSON_HEADERS)).status_code == 204
        for url in (JS, "/app", "/api/shell"):
            denied = await client.get(url, headers={**FETCH, "If-None-Match": first.headers["etag"]})
            assert denied.status_code == 403 and denied.headers["cache-control"] == "no-store"


async def test_signed_in_fonts_are_reused_and_never_gzipped(dashboard, tmp_path):
    dom, auth, web = dashboard
    auth.sessions = StoreSessions(dom.store, auth.dev_token)
    gzipped = {**FETCH, "Accept-Encoding": "gzip"}
    async with client_for(web) as client:
        denied = await client.get(FONT, headers=gzipped)
        assert denied.status_code == 403 and denied.headers["cache-control"] == "no-store"
        assert (await sign_in(client, tmp_path)).status_code == 200
        first = await client.get(FONT, headers=gzipped)
        again = await client.get(FONT, headers={**gzipped, "If-None-Match": first.headers["etag"]})
        assert first.status_code == 200 and first.content == CODE and again.status_code == 304
        for reply in (first, again):
            assert set(reply.headers["cache-control"].split(", ")) == {"private", f"max-age={31_536_000}", "immutable"}
            assert "content-encoding" not in reply.headers
        partial = await client.get(FONT, headers={**gzipped, "Range": "bytes=0-3"})
        assert partial.status_code == 206 and partial.headers["cache-control"] == "no-store"
        for url, status in ((FONT.replace("KSUi6", "KSUi7"), 404), ("/static/app/assets/plain.woff2", 200)):
            reply = await client.get(url, headers=gzipped)
            assert reply.status_code == status and reply.headers["cache-control"] == "no-store", url


async def test_concurrent_loads_compress_once_and_a_changed_file_is_read_again(make_app, browser, assets, monkeypatch):
    calls = []
    compress = gzip.compress

    def record(data, **kwargs):
        calls.append(len(data))
        return compress(data, **kwargs)

    monkeypatch.setattr(gzip, "compress", record)
    async with browser(make_app()) as client:
        first = await asyncio.gather(*(client.get(JS) for _ in range(3)))
        assert all(r.content == CODE for r in first)
        assert calls == [len(CODE)]
        (assets.parent / "assets" / JS.split("/")[-1]).write_bytes(CODE + b"/* changed */")
        changed = await client.get(JS, headers={"If-None-Match": first[0].headers["etag"]})
        assert changed.content.endswith(b"/* changed */") and len(calls) == 2


async def test_preload_only_the_requested_page_from_the_current_build(make_app, browser, assets):
    folder = assets.parent / "assets"
    (folder / "Jobs-invalid.js").write_bytes(CODE)
    async with browser(make_app()) as client:
        assert "link" not in (await client.get("/app/work/jobs")).headers
        (folder / "Jobs-A1b2_C-3.js").write_bytes(CODE)
        page = await client.get("/app/work/jobs?filter=other")
        assert page.headers["link"] == "</static/app/assets/Jobs-A1b2_C-3.js>; rel=modulepreload; crossorigin"
        assert "link" not in (await client.get("/app")).headers
        assert "link" not in (await client.get("/app/memory")).headers
