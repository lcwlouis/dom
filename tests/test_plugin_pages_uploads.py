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

UPLOADING = MANIFEST.replace('entry = "page/index.html"', 'uploads = true')
TEMPLATE_FILES = {"main.py": FILES["main.py"]}
OTHER = -100888
SECOND = 4343


def post(http, config, path, body):
    return http.post(path, content=json.dumps(body), headers={
        "Content-Type": "application/json", "Origin": ORIGIN, **config["headers"]})


def upload(http, config, data: bytes):
    return post(http, config, "/api/upload", {"data": base64.b64encode(data).decode()})


async def page_in_groups(make_app, monkeypatch, manifest=UPLOADING, *, legacy=False):
    app = make_app()
    members, _ = sharing(app)
    members[GROUP].add(SECOND)
    members[OTHER] = {FRIEND}
    await approved(app, monkeypatch, manifest, FILES if manifest == MANIFEST else TEMPLATE_FILES)
    state, clock = state_for(app)
    if legacy:
        # Reconstruct an old, pre-template session solely to exercise legacy file retention and cleanup.
        original = state.open

        async def old_session(ticket):
            shell, session = await original(ticket)
            session.template = False
            return shell, session

        monkeypatch.setattr(state, "open", old_session)
    group = await shared(app, state)
    other = await shared(app, state, chat_id=OTHER)
    return app, state, group, other, clock


async def test_a_viewer_uploads_a_photo_without_its_metadata_and_the_page_shows_it(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    app, state, group, other, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        assert (await upload(http, config, data)).status_code == 415
    assert not (app.home.root / uploads.FOLDER).exists() or not list((app.home.root / uploads.FOLDER).rglob("*.*"))


async def test_big_images_are_scaled_to_4096_and_webp_is_kept(make_app, monkeypatch):
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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

    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
    assert "dom:fields" not in pages.BRIDGE and "/api/upload" not in pages.SHELL_SCRIPT
    document = pages.shell_document("T", "/f/x", {"uploads": True, "viewer": {}, "headers": {}, "call": "/api/call"})
    assert 'accept="image/jpeg,image/png,image/webp"' in document


async def test_forgetting_a_chat_takes_its_uploads_and_the_sweep_removes_files_with_no_row(make_app, monkeypatch):
    app, state, group, other, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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

    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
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
        h.settle(cdp, [found], calls, found)
        assert shell("!document.querySelector('iframe') && !window.dom && document.querySelectorAll('input[type=file]').length === 1")
        def size(w,h):
            cdp.call("Emulation.setDeviceMetricsOverride", {"width":w,"height":h,"deviceScaleFactor":1,"mobile":True}, session=session)
            shell("window.visualViewport.dispatchEvent(new Event('resize'))")
        def visible(selector):
            return shell('''(() => {
                const el=document.querySelector('%s'), r=el.getBoundingClientRect();
                return r.left>=0 && r.right<=innerWidth && r.top>=0 && r.bottom<=visualViewport.height &&
                  document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)===el &&
                  document.documentElement.scrollWidth<=innerWidth &&
                  document.querySelector('#dom-body').scrollWidth<=document.querySelector('#dom-body').clientWidth;
            })()''' % selector)
        for w,height in [(375,568),(390,600)]:
            for theme in ["light","dark"]:
                cdp.call('Emulation.setEmulatedMedia', {'features':[{'name':'prefers-color-scheme','value':theme}]},session=session)
                size(w,height)
                assert shell("matchMedia('(prefers-color-scheme: %s)').matches" % theme)
                assert shell("getComputedStyle(document.body).backgroundColor") == (
                    "rgb(16, 36, 34)" if theme == "dark" else "rgb(245, 250, 249)")
                assert shell(h.PICK_FILE % json.dumps(image))
                h.settle(cdp, [found], calls)
                assert shell("!!document.querySelector('#dom-preview').naturalWidth")
                size(w,height-290)
                shell("document.querySelector('#dom-fields input').focus()")
                shell("document.querySelector('#dom-fields input').scrollIntoView({block:'center'})")
                assert visible('#dom-fields input') and visible('#dom-review') and visible('#dom-cancel')
                shell("document.querySelector('#dom-fields input').value='42'")
                shell("document.querySelector('#dom-review').click()")
                assert visible('#dom-confirm') and visible('#dom-back') and visible('#dom-cancel')
                shell("document.querySelector('#dom-cancel').click()")
                assert shell("!document.querySelector('#dom-sheet').open && !document.querySelector('#dom-preview').src")
        size(390,600)
        shell(h.PICK_FILE % json.dumps(image))
        h.settle(cdp, [found], calls)
        shell("document.querySelector('#dom-fields input').value='42'")
        shell("document.querySelector('#dom-review').click()")
        shell("document.querySelector('#dom-back').click()")
        shell("document.querySelector('#dom-fields input').value='43'")
        shell("document.querySelector('#dom-review').click()")
        summary = shell("document.querySelector('#dom-sheet').innerText")
        shell("document.querySelector('#dom-confirm').click()")
        h.settle(cdp, [found], calls)
        print(json.dumps(summary))
    finally:
        cdp.close()
"""


TRUSTED = UPLOADING + 'submit = "count"\nfields = [{name="quantity", type="integer", limit=999}]\n'


async def test_template_short_phones_cancel_and_confirm(make_app, monkeypatch, working_browser):
    import asyncio
    import socket
    import sys
    from test_plugin_acceptance import BROWSER
    import uvicorn

    app = make_app()
    sharing(app)
    _, ran = await approved(app, monkeypatch, TRUSTED, TEMPLATE_FILES)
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
    summary = json.loads(out)
    assert all(word in summary for word in ("tally", "Board games", "quantity", "43", "Manual"))
    assert [path for path, _ in traffic] == ["/api/confirm", "/api/call"]
    grant, save = [body for _, body in traffic]
    assert set(grant) == {"tool", "args"} and set(save) == {"tool", "args", "confirmation"}
    assert grant["args"] == save["args"] == {"binding": "", "retry": False, "values": ["43"]}
    assert ran[0][1]["values"] == ["43"]
    assert len(ran) == 1 and set(ran[0][1]) == {"op", "key", "revision", "values"}


async def test_only_confirmed_fields_can_be_saved(make_app, monkeypatch):
    _, state, group, other, clock = await page_in_groups(make_app, monkeypatch, TRUSTED)
    async with client(state) as http:
        _, a = await opened_share(http, init_data(group, FRIEND))
        _, b = await opened_share(http, init_data(group, SECOND))
        _, elsewhere = await opened_share(http, init_data(other, FRIEND, chat_instance="other"))
        assert (await upload(http, a, png())).status_code == 403
        args = {"binding": "", "retry": False, "values": ["43"]}
        body = {"tool": "count", "args": args}
        assert (await post(http, a, "/api/call", body)).status_code == 403
        assert (await post(http, a, "/api/call", {"tool": "count", "args": {"filename": "sample.png"}})).status_code == 403
        for bad in ({"values": ["43", "9"]}, {"values": [43]}, {"values": ["1000"]},
                    {"values": ["data:image/png;base64,AAAA"]}, {"file": "sample.png"}, {"revision": False},
                    {"binding": "made_up"}, {"retry": True}):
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


@pytest.mark.parametrize("markup", [
    '<input type=file>', '<main ondrop="event.dataTransfer.files">', '<script>onpaste=e=>e.clipboardData.files</script>',
])
def test_template_rejects_generated_code(markup):
    from dom.plugins.manifest import validate_plugin
    files = {"plugin.toml": TRUSTED.encode(), "main.py": b"pass", "page/index.html": markup.encode()}
    with pytest.raises(ValueError, match="template"):
        validate_plugin("tally", files)
    del files["page/index.html"]
    files["page/app.js"] = b"window.onpaste = event => event.clipboardData.files"
    with pytest.raises(ValueError, match="template"):
        validate_plugin("tally", files)


def test_template_rejects_send():
    with pytest.raises(ValueError, match="send"):
        Manifest.parse(TRUSTED + 'send = true\n')


@pytest.mark.parametrize("extra", [
    {"op": "iVBORw0KGgo", "key": "", "revision": 0},
    {"op": "abc", "key": "123", "revision": 4},
])
async def test_template_rejects_client_identifiers(make_app, monkeypatch, extra):
    _, state, group, _, _ = await page_in_groups(make_app, monkeypatch, TRUSTED)
    async with client(state) as http:
        _, a = await opened_share(http, init_data(group, FRIEND))
        body = {"tool": "count", "args": {"values": ["43"], **extra}}
        assert (await post(http, a, "/api/confirm", body)).status_code == 403


async def test_template_denies_send_and_storage(make_app, monkeypatch):
    _, state, group, _, _ = await page_in_groups(make_app, monkeypatch)
    async with client(state) as http:
        shell, a = await opened_share(http, init_data(group, FRIEND))
        assert "send" not in a and "/api/send" not in shell.text and "<iframe" not in shell.text
        assert "frame-src 'none'" in shell.headers["content-security-policy"]
        assert not state.frames
        for path in ("send", "upload", "uploads", "upload/get", "upload/delete"):
            assert (await post(http, a, "/api/" + path, {"data": base64.b64encode(png()).decode()})).status_code == 403


async def test_template_binds_known_records(make_app, monkeypatch):
    import re

    manifest = TRUSTED.replace('name = "secret"', 'name = "list_items"').replace(
        'scopes = ["owner_dm", "group"]', 'scopes = ["group"]') + 'read = "list_items"\n'
    app, state, group, _, _ = await page_in_groups(make_app, monkeypatch, manifest)
    saved = []

    def run(folder, tool, args, manifest, **kw):
        if tool == "count":
            saved.append(args)
        return json.dumps({"records": [{"id": "23", "revision": 4, "values": ["42"]}]})

    monkeypatch.setattr(app.plugin_runner, "run", run)
    async with client(state) as http:
        _, a = await opened_share(http, init_data(group, FRIEND))
        _, b = await opened_share(http, init_data(group, SECOND))
        read = await post(http, a, "/api/call", {"tool": "list_items", "args": {}})
        row = json.loads(read.json()["result"])["records"][0]
        args = {"binding": row["binding"], "retry": False, "values": ["43"]}
        body = {"tool": "count", "args": args}
        assert (await post(http, b, "/api/confirm", body)).status_code == 403
        for bad in ({"binding": "23"}, {"op": "file_bytes"}, {"key": "23"}, {"revision": 4}):
            assert (await post(http, a, "/api/confirm", {**body, "args": {**args, **bad}})).status_code == 403
        token = (await post(http, a, "/api/confirm", body)).json()["confirmation"]
        changed = {**body, "args": {**args, "binding": ""}, "confirmation": token}
        assert (await post(http, a, "/api/call", changed)).status_code == 403
        assert not saved
        for retry in (False, True):
            body["args"]["retry"] = retry
            token = (await post(http, a, "/api/confirm", body)).json()["confirmation"]
            assert (await post(http, a, "/api/call", {**body, "confirmation": token})).json()["ok"]
        assert saved[0] == saved[1] == {"key": "23", "revision": 4, "values": ["43"], "op": saved[0]["op"]}
        assert re.fullmatch("[0-9a-f]{32}", saved[0]["op"])


def test_template_retry_between_confirmation_and_submit():
    page = Manifest.parse(TRUSTED).page
    gate = pages.Confirmation()
    args = {"binding": "", "retry": False, "values": ["43"]}
    original = gate.issue(page, "count", args, 1)
    retry = {**args, "retry": True}
    renewed = gate.issue(page, "count", retry, 2)
    assert renewed and renewed != original
    saved = gate.redeem(page, "count", retry, renewed, 3)
    assert saved["values"] == ["43"]
    assert gate.redeem(page, "count", args, original, 4) is None
    assert gate.issue(page, "count", {**retry, "values": ["44"]}, 5) is None


def test_template_declares_only_typed_columns_and_values():
    page = Manifest.parse(TRUSTED.replace("integer", "money")).page
    assert pages.valid_values(page, ["251"])
    for value in ("2.51", "1e2", "1,000", "-1", "1000", "01", 1, False):
        assert not pages.valid_values(page, [value])
    for extra in ('columns=["A"]', 'entry="page/index.html"', 'columns=1'):
        with pytest.raises(ValueError):
            Manifest.parse(TRUSTED + extra)


MONEY_LIST = TRUSTED.replace('name = "secret"', 'name = "list_items"').replace(
    'version = "1"', 'version = "1"\nstorage = true').replace(
    'scopes = ["owner_dm", "group"]', 'scopes = ["group"]').replace(
    'fields = [{name="quantity", type="integer", limit=999}]',
    'fields = [{name="supply", type="text", limit=40}, {name="price", type="money", limit=99999},'
    ' {name="deposit", type="money", limit=99999}]') + (
    'read = "list_items"\ncolumns = ["Packing fee"]\nlist_total = "price"\n'
)
MONEY_PLUGIN = """
import json
from _dom import tool, run, load_storage, save_storage

def state():
    return load_storage() or {"records": [], "ops": []}

@tool
def list_items():
    return json.dumps(state())

@tool
def count(op, key, revision, values):
    data = state()
    if op in data["ops"]:
        return json.dumps(data)
    rows = data["records"]
    if key:
        row = next(row for row in rows if row["id"] == key)
        if row["revision"] != revision:
            return json.dumps({"message": "revision conflict", **CONFLICT_ROWS})
    else:
        row = {"id": str(len(rows) + 1)}
        rows.insert(0, row)
    row.update(values=values, revision=revision + 1, amounts=[123])
    data["ops"].append(op)
    save_storage(data)
    return json.dumps(data)

run()
"""


def test_list_total_requires_one_declared_money_field_and_a_read_tool():
    page = Manifest.parse(MONEY_LIST).page
    assert page.list_total == "price"
    for declaration in ('"supply"', '"missing"', '""', '["price", "deposit"]'):
        with pytest.raises(ValueError, match="list_total"):
            Manifest.parse(MONEY_LIST.replace('list_total = "price"', 'list_total = ' + declaration))
    without_read = MONEY_LIST.replace('read = "list_items"\ncolumns = ["Packing fee"]\n', "")
    with pytest.raises(ValueError, match="list_total"):
        Manifest.parse(without_read)

    gate = pages.Confirmation()
    records = [{"id": "1", "revision": 1, "values": ["Gasket", "420", "910"], "amounts": [123]}]
    result = json.loads(gate.present(page, json.dumps({"records": records, "total_cents": 999})))
    assert result["total_cents"] == 420
    assert "id" not in result["records"][0]
    legacy = Manifest.parse(MONEY_LIST.replace('list_total = "price"\n', "")).page
    assert "total_cents" not in json.loads(gate.present(legacy, json.dumps({"records": records})))


MONEY_BROWSER = """
import json, sys, tempfile
from dom.desktop import check_helper as h
browser, origin, first, second, reopened, isolated, dashboard = sys.argv[1:]
with tempfile.TemporaryDirectory() as work:
    cdp = h.open_browser({'browser': browser}, work)
    try:
        calls = h.Calls()
        def open_page(ticket):
            found = h.Width(origin)
            _, session = h.open_target(cdp, origin + '/o/' + ticket, 375, 568, found)
            h.settle(cdp, [found], calls, found)
            def shell(js):
                return h.shell_value(cdp, session, js)
            return shell, found

        a, found = open_page(first)
        def settle(watcher=found):
            h.settle(cdp, [watcher], calls)

        def enter(supply, price):
            a('''
                document.querySelector('[name=supply]').value = %s;
                document.querySelector('[name=price]').value = %s;
                document.querySelector('[name=deposit]').value = '9.10';
                document.querySelector('#dom-save').click();
            ''' % (json.dumps(supply), json.dumps(price)))

        def confirm():
            a("document.querySelector('#dom-confirm').click()")
            settle()

        for invalid in ('4,20', '4.201', '1e2', '04.20', '1000'):
            enter('Gasket', invalid)
            assert not a("document.querySelector('#dom-sheet').open")
            assert 'price' in a("document.querySelector('#dom-status').textContent")
        enter('Gasket', '4.20')
        assert a("document.querySelector('#dom-sheet').open")
        assert 'Board games' in a("document.querySelector('#dom-recipient').textContent")
        assert 'price: 4.20 units' in a("document.querySelector('#dom-summary').textContent")
        confirm()
        assert 'Press Save again to retry' in a("document.querySelector('#dom-status').textContent")
        enter('Gasket', '4.2')
        assert 'Retry' in a("document.querySelector('#dom-notice').textContent")
        confirm()
        enter('Clamp', '1.65')
        confirm()

        def assert_list(shell, amounts, total):
            shown_total = shell("document.querySelector('#dom-list-total').textContent")
            assert shown_total == 'List total (price): ' + total + ' units', shown_total
            rows = shell("[...document.querySelectorAll('article')].map(row => row.innerText)")
            assert len(rows) == 2
            for row, name, amount in zip(rows, ['Clamp', 'Gasket'], amounts):
                assert name in row and 'price: ' + amount + ' units' in row and 'Packing fee' in row
                assert 'Total:' not in row  # a list_total page totals the list, not each record

        assert_list(a, ['1.65', '4.20'], '5.85')
        edit = "document.querySelectorAll('article button')[1].click()"
        price = "document.querySelector('[name=price]')"
        a(edit)
        assert a(price + ".value") == '4.20'
        b, peer = open_page(second)
        b(edit)
        b(price + ".value = '4.50'; document.querySelector('#dom-save').click()")
        b("document.querySelector('#dom-confirm').click()")
        settle(peer)
        status = "document.querySelector('#dom-status').textContent"
        assert b(status) == 'Saved.', (
            b(status), b("document.querySelector('#dom-notice').textContent"),
            b("document.body.innerText"),
        )
        assert_list(b, ['1.65', '4.50'], '6.15')

        a(price + ".value = '4.45'; document.querySelector('#dom-save').click()")
        confirm()
        message = "document.querySelector('[data-message]').innerText"
        help_text = "document.querySelector('#dom-conflict-help').innerText"
        assert a(message) == 'revision conflict'
        assert 'Edit' in a(help_text)
        assert a(price + ".value") == '4.45'
        assert a("document.querySelectorAll('article h3')[1].textContent").endswith('revision 2')
        a("document.querySelector('#dom-save').click()")
        assert not a("document.querySelector('#dom-sheet').open")
        assert a(message) == 'revision conflict' and 'Edit' in a(help_text)
        assert a(price + ".value") == '4.45'

        a(edit)
        assert not a(help_text)
        assert a(price + ".value") == '4.50'
        a(price + ".value = '4.45'; document.querySelector('#dom-save').click()")
        assert 'price: 4.45 units' in a("document.querySelector('#dom-summary').textContent")
        confirm()
        assert_list(a, ['1.65', '4.45'], '6.10')
        b("document.querySelector('#dom-refresh').click()")
        settle(peer)
        assert_list(b, ['1.65', '4.45'], '6.10')
        for ticket in (reopened, dashboard):
            viewer, _ = open_page(ticket)
            assert_list(viewer, ['1.65', '4.45'], '6.10')
            if ticket == dashboard:
                assert 'Board games' in viewer("document.querySelector('#dom-audience').innerText")
        other, _ = open_page(isolated)
        assert other("document.querySelectorAll('article').length") == 0
        assert other("document.querySelector('#dom-list-total').textContent") == 'List total (price): 0.00 units'
    finally:
        cdp.close()
"""


@pytest.mark.parametrize("conflict_shape", ["with_records", "bare"])
async def test_money_list_in_real_shared_template(make_app, monkeypatch, working_browser, conflict_shape):
    import asyncio
    import socket
    import sys

    import uvicorn

    from test_plugin_acceptance import BROWSER, LocalPlugins

    app = make_app()
    members, _ = sharing(app)
    members[GROUP].add(SECOND)
    members[OTHER] = {FRIEND}
    conflict_rows = '{"records": rows}' if conflict_shape == "with_records" else '{}'
    plugin = MONEY_PLUGIN.replace("CONFLICT_ROWS", conflict_rows)
    with monkeypatch.context() as approving:
        row, _ = await approved(app, approving, MONEY_LIST, {"main.py": plugin})
    runner = LocalPlugins()
    monkeypatch.setattr(app.plugin_runner, "self_test", runner.self_test)
    operations = []

    def execute(snapshot, request, *args, **kwargs):
        call = json.loads(request)
        if call["tool"] == "count":
            operations.append(call["args"])
        return runner._execute_locked(snapshot, request, *args, **kwargs)

    monkeypatch.setattr(app.plugin_runner, "_execute_locked", execute)
    state, _ = state_for(app)
    group, other = await shared(app, state), await shared(app, state, chat_id=OTHER)
    tickets = []
    for share, viewer, instance in [(group, FRIEND, "first"), (group, SECOND, "first"),
                                    (group, FRIEND, "first"), (other, FRIEND, "other")]:
        status, ticket = await state.open_share(init_data(share, viewer, chat_instance=instance))
        assert status == 200
        tickets.append(ticket)
    tickets.append((await state.owner_link("tally", share_id=group)).split("/")[-1])

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        state._origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        web = plugin_pages.create_pages_app(state)
        dropped = False

        @web.middleware("http")
        async def drop_first_save_response(request, call_next):
            nonlocal dropped
            response = await call_next(request)
            if request.url.path == "/api/call" and operations and not dropped:
                dropped = True
                return plugin_pages.JSONResponse({"ok": False}, status_code=503)
            return response

        server = plugin_pages.PagesServer(uvicorn.Config(web, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(60):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", MONEY_BROWSER, BROWSER, state.origin, *tickets)
                try:
                    assert await proc.wait() == 0, operations
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
        finally:
            server.should_exit = True
            await task

    first, retry, newer, peer_edit, conflict, edit = operations
    assert first == retry and first["values"] == ["Gasket", "420", "910"]
    assert newer["values"] == ["Clamp", "165", "910"]
    assert peer_edit["values"] == ["Gasket", "450", "910"] and peer_edit["revision"] == 1
    assert conflict["values"] == edit["values"] == ["Gasket", "445", "910"]
    assert conflict["revision"] == 1 and edit["revision"] == 2
    assert conflict["op"] != edit["op"]
    persisted = json.loads(app.store.read_plugin_storage("tally", row["hash"], chat=GROUP))
    assert [item["revision"] for item in persisted["records"]] == [1, 3]
    assert len(persisted["ops"]) == 4 and app.store.read_plugin_storage("tally", row["hash"], chat=OTHER) is None


async def test_unsupported_files_do_not_use_the_successful_upload_allowance(make_app, monkeypatch):
    _, state, group, _, _ = await page_in_groups(make_app, monkeypatch, legacy=True)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(group, FRIEND))
        empty = await upload(http, config, b"")
        assert "empty" in empty.json()["error"].lower()
        for raw in (b"x", b"GIF89a", b"<svg>", b"invalid", png()[:16]):
            assert (await upload(http, config, raw)).status_code == 415
        for _ in range(plugin_pages.UPLOADS_PER_VIEWER):
            assert (await upload(http, config, png())).status_code == 200
        assert (await upload(http, config, png())).status_code == 429
