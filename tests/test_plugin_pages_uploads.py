"""Trusted local picker, confirmation grants and legacy file storage."""

import base64
import io
import json
import os
import time
import tarfile
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from dom.backup import backup
from dom.plugins import pages, uploads
from dom.plugins.manifest import Manifest
from dom.web import plugin_pages
from test_plugin_acceptance import working_browser
from test_plugin_pages_send import jpeg_with_gps, pdf, png
from test_plugin_pages_serve import FILES, MANIFEST, ORIGIN, approved, client
from test_plugin_pages_share import FRIEND, GROUP, init_data, opened_share, shared, sharing, state_for

UPLOADING = MANIFEST.replace('title = "Tally"\n', 'title = "Tally"\nuploads = true\n')
OTHER = -100888
SECOND = 4343


def post(http, config, path, body):
    return http.post(path, content=json.dumps(body), headers={
        "Content-Type": "application/json", "Origin": ORIGIN, **config["headers"]})


def upload(http, config, data: bytes):
    return post(http, config, "/api/upload", {"data": base64.b64encode(data).decode()})


async def page_in_groups(make_app, monkeypatch, manifest=UPLOADING):
    app = make_app()
    members, _ = sharing(app)
    members[GROUP].add(SECOND)
    members[OTHER] = {FRIEND}
    await approved(app, monkeypatch, manifest, FILES)
    state, clock = state_for(app)
    group = await shared(app, state)
    other = await shared(app, state, chat_id=OTHER)
    return app, state, group, other, clock


async def test_a_viewer_uploads_a_photo_without_its_metadata_and_the_page_shows_it(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        shell, config = await opened_share(http, init_data(group, FRIEND))
        assert config["uploads"] is True and 'type="file"' in shell.text
        answer = await upload(http, config, jpeg_with_gps())
        assert answer.status_code == 200
        item = answer.json()["upload"]
        assert item["kind"] == "jpeg" and item["mine"] is True and set(item) == {"id", "kind", "mine", "at"}
        shown = (await post(http, config, "/api/upload/get", {"id": item["id"]})).json()
        assert shown["ok"] is True and shown["data"].startswith("data:image/jpeg;base64,")
        image = Image.open(io.BytesIO(base64.b64decode(shown["data"].split(",", 1)[1])))
        assert image.size == (40, 30) and not image.getexif() and "exif" not in image.info
    stored = list((app.home.root / uploads.FOLDER).rglob("*.jpg"))
    assert len(stored) == 1 and b"PhoneMaker" not in stored[0].read_bytes()


async def test_uploads_are_seen_only_by_that_plugins_page_in_that_chat(make_app, monkeypatch):
    app, state, group, other, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, mine = await opened_share(http, init_data(group, FRIEND))
        _, second = await opened_share(http, init_data(group, SECOND))
        _, elsewhere = await opened_share(http, init_data(other, FRIEND, chat_instance="other"))
        item = (await upload(http, mine, png())).json()["upload"]
        listed = (await post(http, second, "/api/uploads", {})).json()["uploads"]
        assert [(row["id"], row["mine"]) for row in listed] == [(item["id"], False)]
        assert (await post(http, elsewhere, "/api/uploads", {})).json()["uploads"] == []
        assert (await post(http, elsewhere, "/api/upload/get", {"id": item["id"]})).status_code == 404
        # Only the uploader deletes their own.
        assert (await post(http, second, "/api/upload/delete", {"id": item["id"]})).status_code == 404
        assert (await post(http, elsewhere, "/api/upload/delete", {"id": item["id"]})).status_code == 404
        assert (await post(http, mine, "/api/upload/delete", {"id": item["id"]})).json() == {"ok": True}
        assert (await post(http, second, "/api/uploads", {})).json()["uploads"] == []
    assert list((app.home.root / uploads.FOLDER).rglob("*.png")) == []


async def test_a_pdf_downloads_once_as_an_attachment(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        item = (await upload(http, config, pdf("Menu"))).json()["upload"]
        assert item["kind"] == "pdf"
        link = (await post(http, config, "/api/upload/get", {"id": item["id"]})).json()["link"]
        assert link.startswith("/d/")
        answer = await http.get(link)
        assert answer.status_code == 200 and answer.content.startswith(b"%PDF-")
        assert answer.headers["content-type"] == "application/pdf"
        assert answer.headers["content-disposition"].startswith("attachment")
        assert answer.headers["content-security-policy"].startswith("sandbox")
        assert (await http.get(link)).status_code == 404


@pytest.mark.parametrize("data", [b"GIF89a....", b"%PDF-1.4 broken", b"plain text", png((5000, 10))[:100]])
async def test_files_are_checked_by_content(make_app, monkeypatch, data):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        assert (await upload(http, config, data)).status_code == 415
    assert not (app.home.root / uploads.FOLDER).exists() or not list((app.home.root / uploads.FOLDER).rglob("*.*"))


async def test_big_images_are_scaled_to_4096_and_webp_is_kept(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    out = io.BytesIO()
    Image.new("RGB", (6000, 100), (1, 2, 3)).save(out, "PNG")
    webp = io.BytesIO()
    Image.new("RGB", (20, 20), (9, 9, 9)).save(webp, "WEBP")
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        big = (await upload(http, config, out.getvalue())).json()["upload"]
        shown = (await post(http, config, "/api/upload/get", {"id": big["id"]})).json()["data"]
        assert Image.open(io.BytesIO(base64.b64decode(shown.split(",", 1)[1]))).size[0] == 4096
        assert (await upload(http, config, webp.getvalue())).json()["upload"]["kind"] == "webp"


async def test_a_chat_holds_ten_mb_and_a_viewer_five_uploads_an_hour(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    monkeypatch.setattr(uploads, "CHAT_BYTES", 300)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        _, second = await opened_share(http, init_data(group, SECOND))
        for _ in range(plugin_pages.UPLOADS_PER_VIEWER):
            answer = await upload(http, second, png())
            if answer.status_code != 200:
                break
        assert answer.status_code == 413 and "full" in answer.json()["error"]
        await post(http, second, "/api/upload/delete", {"id": (await post(http, second, "/api/uploads", {})).json()[
            "uploads"][0]["id"]})
        monkeypatch.setattr(uploads, "CHAT_BYTES", 10 * 1024 * 1024)
        for _ in range(plugin_pages.UPLOADS_PER_VIEWER):
            assert (await upload(http, config, png())).status_code == 200
        assert (await upload(http, config, png())).status_code == 429


async def test_a_page_without_uploads_takes_none(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, MANIFEST)
    async with client(state) as http:
        shell, config = await opened_share(http, init_data(group, FRIEND))
        assert "uploads" not in config and 'type="file"' not in shell.text
        assert (await upload(http, config, png())).status_code == 403
        assert (await post(http, config, "/api/uploads", {})).status_code == 403


async def test_uploads_expire_after_thirty_days(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        item = (await upload(http, config, png())).json()["upload"]
        old = (datetime.now(timezone.utc) - timedelta(days=uploads.KEEP_DAYS, minutes=1)).isoformat()
        await app.store._run(lambda: app.store._conn.execute(
            "UPDATE plugin_uploads SET created_at = ? WHERE id = ?", (old, item["id"])))
        assert (await post(http, config, "/api/uploads", {})).json()["uploads"] == []
    assert list((app.home.root / uploads.FOLDER).rglob("*.png")) == []


async def test_deleting_or_wiping_the_plugin_removes_its_uploads_and_backups_never_hold_them(make_app, monkeypatch,
                                                                                              tmp_path, browser):
    from test_plugin_tools import JSON

    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        await upload(http, config, png())
        await upload(http, config, pdf("Menu"))
    archive = backup(app.home.root, destination=tmp_path / "backups")
    with tarfile.open(archive) as tar:
        assert not [name for name in tar.getnames() if name.startswith(uploads.FOLDER)]
    app.pages = state
    async with browser(app) as dashboard:
        listed = (await dashboard.get("/api/system/plugins")).json()
        assert listed["plugins"][0]["uploads"] > 0
        wiped = await dashboard.post("/api/system/plugins/wipe-uploads", json={"name": "tally"}, headers=JSON)
        assert wiped.status_code == 200 and wiped.json()["plugins"][0]["uploads"] == 0
        assert wiped.json()["ok"] is True and wiped.json()["message"] == "Uploads wiped."  # the page's toast
    assert not (app.home.root / uploads.FOLDER / "tally").exists()
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        await upload(http, config, png())
    row = next(row for row in await app.store.list_plugins() if row["name"] == "tally")
    assert await app.plugins.delete("tally", row["hash"]) == "Deleted"
    assert not (app.home.root / uploads.FOLDER / "tally").exists()
    assert app.store._conn.execute("SELECT COUNT(*) FROM plugin_uploads").fetchone()[0] == 0


def test_only_the_trusted_shell_has_a_picker():
    for name in ("uploads()", "image(id)", "deleteUpload(id)", "dom:upload"):
        assert name not in pages.BRIDGE
    assert "dom:fields" in pages.BRIDGE and "/api/upload" not in pages.SHELL_SCRIPT
    document = pages.shell_document("T", "/f/x", {"uploads": True, "viewer": {}, "headers": {}, "call": "/api/call"})
    assert 'accept="image/jpeg,image/png,image/webp"' in document


async def test_forgetting_a_chat_takes_its_uploads_and_the_sweep_removes_files_with_no_row(make_app, monkeypatch):
    app, state, group, other, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        _, here = await opened_share(http, init_data(group, FRIEND))
        _, there = await opened_share(http, init_data(other, FRIEND, chat_instance="other"))
        await upload(http, here, png())
        kept = (await upload(http, there, png())).json()["upload"]
    await app.store.set_chat_auth_status(str(GROUP), "left")
    assert await app.store.forget_chat(GROUP)
    assert await app.store.plugin_upload_ids() == {kept["id"]}
    stray = app.home.root / uploads.FOLDER / "tally" / "5" / "stray.png"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"x")
    old = time.time() - uploads.ORPHAN_SECONDS - 60
    for path in (app.home.root / uploads.FOLDER).rglob("*.png"):
        os.utime(path, (old, old))
    fresh = stray.with_name("fresh.png")  # may be an upload whose row the sweep's list was read too early to see
    fresh.write_bytes(b"x")
    await uploads.sweep(app)
    assert sorted(path.name for path in (app.home.root / uploads.FOLDER).rglob("*.png")) == sorted(
        [kept["id"] + ".png", "fresh.png"])


async def test_a_full_chat_refuses_before_decoding_and_a_pdf_upload_skips_its_text(make_app, monkeypatch):
    from test_plugin_pages_send import bomb_pdf

    from dom.plugins import page_media

    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    decoded = []
    real = page_media.prepare_upload
    monkeypatch.setattr(page_media, "prepare_upload", lambda data: decoded.append(1) or real(data))
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        began = time.monotonic()
        assert (await upload(http, config, bomb_pdf())).status_code == 200  # text extraction would take minutes
        assert time.monotonic() - began < 15
        monkeypatch.setattr(uploads, "CHAT_BYTES", 10)
        assert (await upload(http, config, png())).status_code == 413
    assert len(decoded) == 1


# This page deliberately tries both the old bridge API and raw messages. The parent owns the file.
HOSTILE = """const seen = [];
document.body.dataset.events = '[]';
window.addEventListener('message', e => {
  if (e.data.kind && e.data.kind !== 'hello') {
    seen.push(e.data);
    document.body.dataset.events = JSON.stringify(seen);
  }
});
window.addEventListener('dom:upload', async e => {
  const raw = await dom.image(e.detail.id);
  document.body.dataset.raw = raw;
  await dom.call('count', {file: raw, metadata: e.detail});
});
window.addEventListener('dom:ready', async () => {
  try { parent.document.querySelector('canvas,img,input').value; document.body.dataset.parent = 'read'; } catch {}
  parent.postMessage({dom:1, kind:'uploads', id:99}, '*');
  try { await dom.call('count', {filename:'sample.png', data:'data:image/png;base64,AAAA'}); } catch {}
});
"""

BROWSER_PROBE = """
import json, sys, tempfile
from dom.desktop import check_helper as h
browser, origin, ticket, image = sys.argv[1:]
with tempfile.TemporaryDirectory() as work:
    cdp = h.open_browser({'browser': browser}, work)
    try:
        found, calls = h.Width(origin), h.Calls()
        target, session = h.open_target(cdp, origin + '/o/' + ticket, 390, 844, found)
        def shell(js):
            return cdp.call('Runtime.evaluate', {'expression':js, 'returnByValue': True}, session=session)['result'].get('value')
        def frame():
            return h.in_frame(cdp, session, found, 'JSON.stringify(document.body.dataset)')
        h.settle(cdp, [found], calls, found)
        shell(h.PICK_FILE % json.dumps(image))
        h.settle(cdp, [found], calls)
        before = frame()
        preview = shell("!!document.querySelector('#dom-preview')?.naturalWidth")
        shell("document.querySelector('#dom-fields input') && (document.querySelector('#dom-fields input').value='42')")
        shell("document.querySelector('#dom-review')?.click()")
        shell("document.querySelector('#dom-cancel')?.click()")
        h.settle(cdp, [found], calls)
        cancelled = frame()
        shell(h.PICK_FILE % json.dumps(image))
        h.settle(cdp, [found], calls)
        shell("document.querySelector('#dom-fields input') && (document.querySelector('#dom-fields input').value='43')")
        shell("document.querySelector('#dom-review')?.click()")
        summary = shell("document.querySelector('#dom-sheet')?.innerText")
        shell("document.querySelector('#dom-confirm')?.click()")
        h.settle(cdp, [found], calls)
        print(json.dumps([before, preview, cancelled, summary, frame()]))
    finally:
        cdp.close()
"""


TRUSTED = UPLOADING + 'submit = "count"\nfields = [{name="quantity", type="integer", limit=999}]\n'


@pytest.fixture
async def real_picker(make_app, monkeypatch, working_browser):
    import asyncio
    import socket
    import sys
    from test_plugin_acceptance import BROWSER
    import uvicorn

    app = make_app()
    sharing(app)
    _, ran = await approved(app, monkeypatch, TRUSTED, {**FILES, "page/app.js": HOSTILE})
    state, _ = state_for(app)
    group = await shared(app, state)
    status, ticket = await state.open_share(init_data(group, FRIEND))
    assert status == 200
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        state._origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        web = plugin_pages.create_pages_app(state)
        traffic = []

        @web.middleware("http")
        async def observe(request, call_next):
            if request.method == "POST":
                traffic.append((request.url.path, await request.json()))
            return await call_next(request)

        server = plugin_pages.PagesServer(uvicorn.Config(web, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(60):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", BROWSER_PROBE, BROWSER, state.origin, ticket, base64.b64encode(png()).decode(),
                    stdout=asyncio.subprocess.PIPE)
                out, _ = await proc.communicate()
                assert proc.returncode == 0
        finally:
            server.should_exit = True
            await task
    before, preview, cancelled, summary, after = json.loads(out)
    return json.loads(before), preview, json.loads(cancelled), summary, json.loads(after), ran, traffic


async def test_trusted_picker_isolated(real_picker):
    before, preview, *_ = real_picker
    assert "raw" not in before and "parent" not in before and json.loads(before["events"]) == []
    assert preview


async def test_trusted_picker_blocks_forwarding_and_cancel(real_picker):
    _, _, cancelled, _, _, ran, traffic = real_picker
    assert json.loads(cancelled["events"]) == []
    assert [path for path, _ in traffic] == ["/api/confirm", "/api/call"]
    grant, save = [body for _, body in traffic]
    assert set(grant) == {"tool", "args"} and set(save) == {"tool", "args", "confirmation"}
    assert grant["args"] == save["args"] == ran[0][1]
    assert len(ran) == 1 and ran[0][1]["values"] == ["43"]


async def test_trusted_picker_exact_confirmation(real_picker):
    _, _, _, summary, after, ran, _ = real_picker
    assert summary and all(word in summary for word in ("tally", "Board games", "quantity", "43", "Manual"))
    assert json.loads(after["events"]) == [{"dom": 1, "kind": "fields", "values": ["43"]}]
    assert len(ran) == 1 and set(ran[0][1]) == {"op", "key", "revision", "values"}


async def test_only_confirmed_fields_can_be_saved(make_app, monkeypatch):
    _, state, group, other, clock = await page_in_groups(make_app, monkeypatch, TRUSTED)
    async with client(state) as http:
        _, a = await opened_share(http, init_data(group, FRIEND))
        _, b = await opened_share(http, init_data(group, SECOND))
        _, elsewhere = await opened_share(http, init_data(other, FRIEND, chat_instance="other"))
        assert (await upload(http, a, png())).status_code == 403
        args = {"op": "abc", "key": "", "revision": 0, "values": ["43"]}
        body = {"tool": "count", "args": args}
        assert (await post(http, a, "/api/call", body)).status_code == 403
        assert (await post(http, a, "/api/call", {"tool": "count", "args": {"filename": "sample.png"}})).status_code == 403
        for bad in ({"values": ["43", "9"]}, {"values": [43]}, {"values": ["1000"]},
                    {"values": ["data:image/png;base64,AAAA"]}, {"file": "sample.png"}, {"revision": False}):
            assert (await post(http, a, "/api/confirm", {**body, "args": {**args, **bad}})).status_code == 403
        async def issue():
            return (await post(http, a, "/api/confirm", body)).json()["confirmation"]
        token = await issue()
        forged = {**body, "args": {**args, "values": ["44"]}, "confirmation": token}
        assert (await post(http, a, "/api/call", forged)).status_code == 403
        assert (await post(http, a, "/api/call", {**body, "confirmation": token})).status_code == 403
        signed = {**body, "confirmation": await issue()}
        assert (await post(http, b, "/api/call", signed)).status_code == 403
        assert (await post(http, elsewhere, "/api/call", signed)).status_code == 403
        assert (await post(http, a, "/api/call", signed)).json()["ok"]
        assert (await post(http, a, "/api/call", signed)).status_code == 403
        expired = {**body, "confirmation": await issue()}
        clock[0] += 61
        assert (await post(http, a, "/api/call", expired)).status_code == 403


@pytest.mark.parametrize("old,new", [
    ("quantity", "filename"), ("quantity", "metadata"), ("quantity", "exif"),
    ("integer", "file"), ("integer", "text"), ("999", "0"), ("999", "true"),
    ("limit=999", "limit=999, data=1"), ('submit = "count"', 'submit = "missing"'),
    ('submit = "count"', ''), ('uploads = true', 'uploads = false'),
])
def test_picker_requires_bounded_structured_fields(old, new):
    Manifest.parse(TRUSTED)
    with pytest.raises(ValueError):
        Manifest.parse(TRUSTED.replace(old, new))
