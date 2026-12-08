"""Plugin pages, stage C PR 11: a page with `send = true` posts an image or file it made into its own chat (spec §7)."""

import base64
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from dom import guard
from dom.plugins import pages
from dom.web import plugin_pages
from test_plugin_pages_serve import FILES, MANIFEST, ORIGIN, approved, client
from test_plugin_pages_share import FRIEND, GROUP, init_data, opened_share, shared, sharing, state_for

SENDING = MANIFEST.replace('title = "Tally"\n', 'title = "Tally"\nsend = true\n')


def png(size=(40, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


def jpeg_with_gps() -> bytes:
    image = Image.new("RGB", (40, 30), (10, 120, 200))
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"  # Make
    exif[0x8825] = {1: "N", 2: (1.0, 17.0, 0.0)}  # GPSInfo
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif)
    return out.getvalue()


def pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


def catch_sends(app):
    sent = []

    async def send_photo(chat_id, photo, **kw):
        sent.append(("photo", chat_id, photo.filename, photo.data, kw.get("caption")))
        return SimpleNamespace(message_id=1)

    async def send_document(chat_id, document, **kw):
        sent.append(("document", chat_id, document.filename, document.data, kw.get("caption")))
        return SimpleNamespace(message_id=2)

    app.bot.send_photo, app.bot.send_document = send_photo, send_document
    return sent


async def page_in_group(make_app, monkeypatch, manifest=SENDING):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch, manifest, FILES)
    sent = catch_sends(app)
    state, clock = state_for(app)
    share = await shared(app, state)
    return app, state, share, sent, clock


def send(http, config, data: bytes, caption="", **extra):
    body = {"data": base64.b64encode(data).decode(), "caption": caption, **extra}
    return http.post("/api/send", content=json.dumps(body), headers={
        "Content-Type": "application/json", "Origin": ORIGIN, **config["headers"]})


async def test_a_page_posts_an_image_into_its_own_chat_without_its_metadata(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert config["send"] == "/api/send"
        answer = await send(http, config, jpeg_with_gps(), "Poll results", name="results")
        assert answer.status_code == 200 and answer.json() == {"ok": True}
    kind, chat, filename, data, caption = sent[0]
    assert (kind, chat, filename) == ("photo", GROUP, "results.jpg")
    assert caption == "Poll results\nFrom the Tally page" and str(FRIEND) not in caption
    image = Image.open(io.BytesIO(data))
    assert image.size == (40, 30) and not image.getexif() and "exif" not in image.info


async def test_a_send_names_no_target_and_only_a_sending_page_may_send(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await send(http, config, png(), chat_id=app.owner_id)).status_code == 400
        assert (await send(http, config, png(), target="owner")).status_code == 400
    assert sent == []
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch, MANIFEST)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert "send" not in config
        assert (await send(http, config, png())).status_code == 403
    assert sent == []


@pytest.mark.parametrize("data, name, status", [
    (png(), "chart.pdf", 415),  # a PNG named .pdf
    (b"%PDF-1.4 not really", "", 415),
    (b"\x00\x01binary", "", 415),
    (png((5000, 10)), "", 415),  # past 4096 px
    (b"a" * (plugin_pages.SEND_BYTES + 1), "", 413),
])
async def test_files_are_checked_by_content(make_app, monkeypatch, data, name, status):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await send(http, config, data, name=name)).status_code == status
    assert sent == []


async def test_pdf_and_csv_go_as_documents_with_their_own_extension(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await send(http, config, pdf("Totals"), name="totals")).json() == {"ok": True}
        assert (await send(http, config, b"choice,votes\npizza,3\n", name="votes.csv")).json() == {"ok": True}
    assert [(kind, name) for kind, _, name, _, _ in sent] == [("document", "totals.pdf"), ("document", "votes.csv")]


async def test_a_private_note_in_the_caption_or_the_file_is_held(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Confidential sample phrase here\n")
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        held = await send(http, config, png(), "Confidential sample phrase here")
        assert held.status_code == 200 and held.json()["ok"] is False and "Not posted" in held.json()["error"]
        assert (await send(http, config, b"note\nConfidential sample phrase here\n")).json()["ok"] is False
        assert (await send(http, config, pdf("Confidential sample phrase here"))).json()["ok"] is False
    assert sent == []
    assert any("Held back" in text and "Tally" in text for _, _, text, _ in app.bot.of("send", app.owner_id))


async def test_the_leak_check_for_that_chat_holds_a_send_and_an_unanswered_one(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.jev = object()
    scores, chats = [app.config.leak_cutoff, None, 0], []

    async def chat_leak_score(dom, jev, chat_id, text, **kw):
        chats.append(chat_id)
        return scores.pop(0)

    monkeypatch.setattr(guard, "chat_leak_score", chat_leak_score)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await send(http, config, png(), "Results")).json()["ok"] is False
        assert (await send(http, config, png(), "Results")).json()["ok"] is False
        assert (await send(http, config, png(), "Results")).json() == {"ok": True}
    assert chats == [GROUP] * 3 and len(sent) == 1


async def test_sends_are_held_per_viewer_and_per_chat(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    members = {GROUP: set(range(7000, 7004))}
    original = app.bot.get_chat_member

    async def get_chat_member(chat_id, user_id, **kw):
        if user_id in members[GROUP]:
            return SimpleNamespace(status="member")
        return await original(chat_id=chat_id, user_id=user_id)

    app.bot.get_chat_member = get_chat_member
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        for _ in range(plugin_pages.SENDS_PER_VIEWER):
            assert (await send(http, config, png())).status_code == 200
        assert (await send(http, config, png())).status_code == 429
        configs = [(await opened_share(http, init_data(share, user)))[1] for user in sorted(members[GROUP])]
        made = plugin_pages.SENDS_PER_VIEWER
        for other in configs:
            for _ in range(plugin_pages.SENDS_PER_VIEWER):
                if made < plugin_pages.SENDS_PER_CHAT:
                    assert (await send(http, other, png())).status_code == 200
                    made += 1
        assert (await send(http, configs[-1], png())).status_code == 429
    assert len(sent) == plugin_pages.SENDS_PER_CHAT


def test_the_bridge_and_shell_carry_sends():
    assert "send(file" in pages.BRIDGE and 'kind: "send"' in pages.BRIDGE
    assert "config.send" in pages.SHELL_SCRIPT and "btoa" in pages.SHELL_SCRIPT
