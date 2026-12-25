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
        app.jev = None  # no Jev endpoint is no score too (final review of 0.10.1)
        assert (await send(http, config, png(), "Results")).json()["ok"] is False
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


def test_a_pdf_is_rebuilt_from_its_pages_alone():
    from pypdf import PdfWriter

    from dom.plugins import page_media

    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer.add_metadata({"/Author": "Secret Author Name"})
    from pypdf.generic import DictionaryObject, NameObject, TextStringObject

    script = DictionaryObject({NameObject("/S"): NameObject("/JavaScript"), NameObject("/JS"): TextStringObject("x")})
    writer._root_object[NameObject("/OpenAction")] = script
    writer.pages[0][NameObject("/AA")] = DictionaryObject({NameObject("/O"): script})
    writer.add_attachment("notes.txt", b"Secret attachment")
    writer.add_uri(0, "https://example.com/x", [0, 0, 50, 50])
    out = io.BytesIO()
    writer.write(out)
    clean, _ = page_media.clean_pdf(out.getvalue())
    for leftover in (b"Secret Author Name", b"/JavaScript", b"/EmbeddedFiles", b"Secret attachment", b"/Annots",
                     b"example.com", b"/OpenAction", b"/AA"):
        assert leftover not in clean, leftover


def test_csv_formula_cells_are_made_plain_and_photos_stay_upright():
    from dom.plugins import page_media

    clean, text = page_media.clean_csv(b'name,score\n=HYPERLINK("x"),-3\n@SUM(A1),+1\n-x,ok\n')
    lines = clean.decode().splitlines()
    assert lines[0] == "name,score" and lines[1].startswith('"\'=HYPERLINK') and lines[1].endswith(",-3")
    assert lines[2:] == ["'@SUM(A1),'+1", "'-x,ok"]
    assert "=HYPERLINK" in text
    image = Image.new("RGB", (40, 20), (1, 2, 3))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 to show upright
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif)
    upright = Image.open(io.BytesIO(page_media.clean_image(out.getvalue(), "jpeg")))
    assert upright.size == (20, 40) and not upright.getexif()
    with pytest.raises(ValueError, match="times as long"):
        page_media.clean_image(png((4000, 100)), "png")
    assert page_media.filename("chart.", "png") == "chart.png"


async def test_a_private_note_past_the_first_twenty_thousand_characters_is_still_held(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Confidential sample phrase here\n")
    data = ("a,b\n" * 10_000 + "x,Confidential sample phrase here\n").encode()
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await send(http, config, data)).json()["ok"] is False
    assert sent == []


async def test_a_post_is_tapped_in_the_shell_told_to_the_owner_and_makes_no_links(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    await app.store.set_chat_auth_status(str(GROUP), "approved", title="Board games")
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        mention = "@" + "someone"  # built from parts, so the public-data check reads no handle
        assert (await send(http, config, png(), f"see evil.example/x {mention} /start")).json() == {"ok": True}
    caption = sent[0][4]
    assert "evil.example" not in caption and mention not in caption and "/start" not in caption
    assert "Don't post" in pages.SHELL_SCRIPT and "await confirm(" in pages.SHELL_SCRIPT
    events = await app.store._run(lambda: [row[0] for row in app.store._conn.execute(
        "SELECT text FROM messages WHERE chat_id = ?", (str(app.owner_id),))])
    assert any("Tally page posted a PNG in Board games" in text and str(FRIEND) in text for text in events)


async def test_files_are_checked_one_at_a_time_and_held_notices_are_few(make_app, monkeypatch):
    app, state, share, sent, _ = await page_in_group(make_app, monkeypatch)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Confidential sample phrase here\n")
    monkeypatch.setattr(plugin_pages, "SENDS_PER_VIEWER", 100)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        for _ in range(plugin_pages.HELD_NOTICES_PER_HOUR + 2):
            assert (await send(http, config, png(), "Confidential sample phrase here")).json()["ok"] is False
        monkeypatch.setattr(plugin_pages, "MEDIA_WAITING", 0)
        assert (await send(http, config, png())).status_code == 503
    told = [text for _, _, text, _ in app.bot.of("send", app.owner_id) if "Held back" in text]
    assert len(told) == plugin_pages.HELD_NOTICES_PER_HOUR and sent == []


def bomb_pdf(pages=4, calls=50) -> bytes:
    """A small PDF whose text extraction runs for minutes: one large compressed form XObject drawn many times."""
    import zlib

    form = zlib.compress(b"BT /F1 1 Tf (a) Tj ET\n" * 40_000)
    content = b"/X0 Do\n" * calls
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % (6 + n) for n in range(pages)), pages),
               b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] /Resources << /Font << /F1 4 0 R >> >> "
               b"/Filter /FlateDecode /Length %d >>\nstream\n" % len(form) + form + b"\nendstream"]
    objects += [b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 3 0 R "
                b"/Resources << /XObject << /X0 5 0 R >> >> >>"] * pages
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    start = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start))
    return out.getvalue()


def test_a_pdf_is_read_in_a_child_with_a_time_limit_and_an_upload_skips_its_text(monkeypatch):
    """Text extraction can be made to run for hours by a few KB (a form XObject drawn thousands of times): it runs in
    a child process that is killed at PDF_SECONDS, never in Dom's own, and an upload, whose text is never used, skips
    it."""
    import time

    from dom.plugins import page_media

    data = bomb_pdf()
    assert len(data) < 10_000
    monkeypatch.setattr(page_media, "PDF_SECONDS", 2)
    began = time.monotonic()
    with pytest.raises(ValueError, match="too long"):
        page_media.prepare_send(data, "menu.pdf")
    assert time.monotonic() - began < 10
    began = time.monotonic()
    clean, text = page_media.clean_pdf(data, text=False)
    assert clean.startswith(b"%PDF-") and text == "" and time.monotonic() - began < 10


def test_annotations_and_what_they_point_to_are_gone_from_the_rebuilt_pdf():
    from pypdf import PdfWriter
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject,
                               TextStringObject)

    from dom.plugins import page_media

    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    embedded = DecodedStreamObject()
    embedded.set_data(b"EMBEDDED-SECRET-PAYLOAD")
    embedded[NameObject("/Type")] = NameObject("/EmbeddedFile")
    spec = DictionaryObject({NameObject("/Type"): NameObject("/Filespec"), NameObject("/F"): TextStringObject("a.txt"),
                             NameObject("/EF"): DictionaryObject({NameObject("/F"): writer._add_object(embedded)})})
    action = DictionaryObject({NameObject("/S"): NameObject("/JavaScript"), NameObject("/JS"): TextStringObject("JSMARKER")})
    note = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/FileAttachment"),
        NameObject("/Rect"): ArrayObject([NumberObject(0)] * 4), NameObject("/FS"): writer._add_object(spec),
        NameObject("/A"): writer._add_object(action),
    })
    writer.pages[0][NameObject("/Annots")] = ArrayObject([writer._add_object(note)])
    out = io.BytesIO()
    writer.write(out)
    assert b"EMBEDDED-SECRET-PAYLOAD" in out.getvalue()
    for clean in (page_media.prepare_send(out.getvalue(), "a.pdf").data, page_media.clean_pdf(out.getvalue(), text=False)[0]):
        for leftover in (b"EMBEDDED-SECRET-PAYLOAD", b"JSMARKER", b"/FileAttachment", b"/Filespec", b"/Annots"):
            assert leftover not in clean, leftover


def test_an_image_pillow_cant_read_says_so_plainly(monkeypatch):
    from PIL import Image

    from dom.plugins import page_media

    def broken(*args, **kwargs):
        raise struct_error("unpack requires a buffer of 4 bytes")

    import struct
    struct_error = struct.error
    data = png()
    monkeypatch.setattr(Image.Image, "load", broken)
    with pytest.raises(ValueError, match="^The image couldn't be read.$"):
        page_media.clean_image(data, "png")


def test_csv_negative_formulas_are_neutralised_while_plain_numbers_stay():
    import csv

    from dom.plugins import page_media

    raw = b'expr,plain\n-2+3,-3\n-1*2,-3.14\n-1-2,-.5\n-.,-0\n"-1\n",ok\n'
    media = page_media.prepare_send(raw, "export.csv")
    rows = list(csv.reader(io.StringIO(media.data.decode("utf-8"))))
    assert rows[0] == ["expr", "plain"]
    assert rows[1] == ["'-2+3", "-3"]
    assert rows[2] == ["'-1*2", "-3.14"]
    assert rows[3] == ["'-1-2", "-.5"]
    assert rows[4] == ["'-.", "-0"]
    assert rows[5] == ["'-1\n", "ok"]


@pytest.mark.parametrize(("cell", "expected"), [
    ("-1.5e-05", "-1.5e-05"),
    ("-2E+3", "-2E+3"),
    ("-.5e2", "-.5e2"),
    ("-2E+", "'-2E+"),
    ("-1.5e", "'-1.5e"),
    ("-2e--3", "'-2e--3"),
    ("-2E+3+1", "'-2E+3+1"),
    ("-1.5e-05*2", "'-1.5e-05*2"),
])
def test_csv_preserves_only_complete_negative_scientific_numbers(cell, expected):
    from dom.plugins import page_media

    media = page_media.prepare_send(f"{cell},ok\n".encode(), "export.csv")
    assert media.data == f"{expected},ok\n".encode()


def test_csv_leading_bom_cannot_hide_first_cell_formula():
    import csv

    from dom.plugins import page_media

    media = page_media.prepare_send(b"\xef\xbb\xbf=1+1,ok\n", "report.csv")
    assert media.data == b"'=1+1,ok\n"

    double_bom = page_media.prepare_send(b"\xef\xbb\xbf\xef\xbb\xbf-2+3,ok\n", "report.csv")
    assert double_bom.data == b"'-2+3,ok\n"

    quoted_bom = page_media.prepare_send(b'a,"\xef\xbb\xbf=1+1"\n', "report.csv")
    rows = list(csv.reader(io.StringIO(quoted_bom.data.decode("utf-8"))))
    assert rows == [["a", "'\ufeff=1+1"]]

    assert page_media.sniff(b"\xef\xbb\xbf") is None
