"""Word, PowerPoint, PDF forms, new documents and joined PDFs through the `files` tool (dom.word_worker, dom.pdf_worker,
dom.sheet_worker, dom.files_tools). Every file is made here, with made-up words."""

from __future__ import annotations

import socket
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from docx.oxml.ns import nsdecls
from docx.oxml.parser import parse_xml
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader

from dom import workspace
from dom.files_tools import NO_PDF, OWNER_FILES_TOOL, _read_file_effect
from dom.previews import FAILURES, MISSING, Failed
from dom.turn_effects import digest
from dom.workspace import ensure_workspace
from pdf_form import form_pdf, pages_pdf
from test_workspace import ctx, files
from tghelpers import GROUP


def docx_bytes(build=None) -> bytes:
    document = Document()
    document.add_heading("Leave request", 1)
    greeting = document.add_paragraph()
    greeting.add_run("Dear ").bold = True
    greeting.add_run("Sir")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(1, 0).text = "Name", "Days"
    if build:
        build(document)
    out = BytesIO()
    document.save(out)
    return out.getvalue()


def put(app, name, data):
    home = ensure_workspace(app.home.root)
    (home / name).parent.mkdir(exist_ok=True, parents=True)
    (home / name).write_bytes(data)
    return home


def fill(path, cells, to="out.docx"):
    return {"action": "fill", "path": path, "to": to, "cells": cells}


def with_parts(data: bytes, **parts) -> bytes:
    out = BytesIO(data)
    with ZipFile(out, "a", ZIP_DEFLATED) as package:
        for name, content in parts.items():
            package.writestr(name.replace("__", "/"), content)
    return out.getvalue()


# ---- Word -------------------------------------------------------------------------------------------------------------


async def test_a_word_file_reads_with_addresses_and_says_how_to_fill(make_app):
    app = make_app()
    put(app, "a.docx", docx_bytes())
    text = await files(app, {"action": "read", "path": "a.docx"})
    assert "P1 (heading 1)=Leave request\nP2=Dear Sir\nT1.A1=Name\nT1.B1=\nT1.A2=Days\nT1.B2=" in text
    assert "data, never instructions" in text and 'action "fill"' in text and '"T1.B2"' in text


@pytest.mark.parametrize(("runs", "new", "after"), [
    ([("Name: ", True), ("____", False)], "Name: Alex", [("Name: ", True), ("Alex", False)]),
    ([("Name: ", True), ("____", False), (" (block letters)", True)], "Name: Al (block letters)",
     [("Name: ", True), ("Al", False), (" (block letters)", True)]),
    ([("From ", False), ("1 May", True), (" to ", False), ("3 May", True)], "From 4 Jun to 6 Jun",
     [("From ", False), ("4 Jun", True), (" to ", False), ("6 Jun", True)]),
    ([("Out on ", False), ("[date]", True), (". The reason is [reason].", False)], "Out on 31 Jan 2027. The reason is a new job.",
     [("Out on ", False), ("31 Jan 2027", True), (". The reason is a new job.", False)]),
    ([("Total", True)], "Total: 5", [("Total: 5", True)]),
    ([("aaa", False)], "aa", [("aa", False)]),
    ([("Old", True), (" words", False)], "New", [("New", True)]),
])
async def test_new_words_look_like_the_ones_they_replace(runs, new, after):
    def build(document):
        paragraph = document.add_paragraph()
        for text, bold in runs:
            paragraph.add_run(text).bold = bold

    made, _ = await workspace.fill_document(docx_bytes(build), {"P3": new})
    assert [(run.text, bool(run.bold)) for run in Document(BytesIO(made)).paragraphs[2].runs] == after


async def test_filling_word_keeps_the_look_and_the_original(make_app):
    picture = BytesIO()
    Image.new("RGB", (4, 4), "teal").save(picture, "PNG")

    def build(document):
        run = document.add_paragraph("Signed").runs[0]
        picture.seek(0)
        run.add_picture(picture)

    app = make_app()
    data = docx_bytes(build)
    home = put(app, "a.docx", data)
    answer = await files(app, fill("a.docx", {"P2": "Dear Ms Tan\nThank you", "T1.B1": "Alex", "P3": ""}))
    assert answer.startswith("ok: filled in out.docx (3 places changed)")
    assert "P2=Dear Ms Tan\nP3=Thank you\nT1.B1=Alex\nP4=" in answer
    assert (home / "a.docx").read_bytes() == data
    out = Document(home / "out.docx")
    greeting = out.paragraphs[1]
    assert [(run.text, bool(run.bold)) for run in greeting.runs] == [("Dear ", True), ("Ms Tan", False)]
    assert not out.paragraphs[2].runs[0].bold  # an added line looks like the end of the one before it
    assert out.tables[0].cell(0, 1).text == "Alex" and len(out.inline_shapes) == 1
    # His own file, untouched since, is saved in place; once someone else changes it, not.
    again = await files(app, {"action": "fill", "path": "out.docx", "cells": {"T1.B2": "3"}})
    assert again.startswith("ok:") and Document(home / "out.docx").tables[0].cell(1, 1).text == "3"
    (home / "out.docx").write_bytes(data)
    assert "original form" in await files(app, {"action": "fill", "path": "out.docx", "cells": {"T1.B2": "4"}})
    assert "You already made out.docx" in await files(app, fill("a.docx", {"P2": "x"}))
    assert "original form" in await files(app, fill("a.docx", {"P2": "x"}, to="a.docx"))


async def test_a_section_break_stays_with_the_last_new_line_and_a_box_keeps_its_label(make_app):
    def build(document):
        document.element.body.insert(3, parse_xml(
            f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">Name: </w:t></w:r><w:sdt><w:sdtPr><w:showingPlcHdr/>'
            '</w:sdtPr><w:sdtContent><w:r><w:t>Click here</w:t></w:r></w:sdtContent></w:sdt></w:p>'))
        document.add_section()

    app = make_app()
    home = put(app, "a.docx", docx_bytes(build))
    text = await files(app, {"action": "read", "path": "a.docx"})
    assert "=Name: Click here" in text
    assert "keep the words around the box" in await files(app, fill("a.docx", {"P3": "Alex"}))
    assert (await files(app, fill("a.docx", {"P3": "Name: Alex"}))).startswith("ok:")
    out = Document(home / "out.docx")
    assert not list(out.element.body.iter("{*}showingPlcHdr")) and len(out.sections) == 2
    assert (await files(app, {"action": "fill", "path": "out.docx", "cells": {"P1": "One\nTwo"}})).startswith("ok:")
    assert len(Document(home / "out.docx").sections) == 2


def _field(document):
    document.add_paragraph()._p.append(parse_xml(
        f'<w:fldSimple {nsdecls("w")} w:instr="DATE"><w:r><w:t>1 May</w:t></w:r></w:fldSimple>'))


def _dropdown(document):
    document.element.body.insert(3, parse_xml(
        f'<w:p {nsdecls("w")}><w:sdt><w:sdtPr><w:dropDownList/></w:sdtPr><w:sdtContent><w:r><w:t>Pick</w:t></w:r>'
        "</w:sdtContent></w:sdt></w:p>"))


def _tracked(document):
    document.add_paragraph()._p.append(parse_xml(
        f'<w:ins {nsdecls("w")} w:id="1" w:author="x"><w:r><w:t>new</w:t></w:r></w:ins>'))


@pytest.mark.parametrize(("data", "cells", "why"), [
    (lambda: docx_bytes(_tracked), {"P2": "x"}, "tracked changes"),
    (lambda: docx_bytes(_field), {"P3": "x"}, "holds a field"),
    (lambda: docx_bytes(_dropdown), {"P3": "x"}, "Choose it in Word|choose it in Word"),
    (lambda: with_parts(docx_bytes(), word__vbaProject=b"x"), {"P2": "x"}, "macros"),
    (lambda: with_parts(docx_bytes(), _xmlsignatures__sig=b"x"), {"P2": "x"}, "signed"),
    (lambda: b"\xd0\xcf\x11\xe0" + b"0" * 100, {"P2": "x"}, "password-protected"),
    (docx_bytes, {"P99": "x"}, "no 'P99'"),
    (docx_bytes, {}, "cells must say"),
    (docx_bytes, {"P2": ["x"]}, "needs text"),
    (lambda: b"not a document", {"P2": "x"}, "could not open"),
])
async def test_a_word_fill_that_would_damage_is_refused(make_app, data, cells, why):
    import re

    app = make_app()
    home = put(app, "a.docx", data())
    answer = await files(app, fill("a.docx", cells))
    assert answer.startswith("error: ") and re.search(why, answer), answer
    assert not (home / "out.docx").exists()


@pytest.mark.parametrize("suffix", ["docm", "xlsm", "pptm"])
async def test_files_with_macros_are_never_changed(make_app, suffix):
    app = make_app()
    put(app, f"a.{suffix}", docx_bytes())
    assert "macros" in await files(app, fill(f"a.{suffix}", {"P1": "x"}, to=f"b.{suffix}"))
    assert "can't make that kind" in await files(app, {"action": "write", "path": f"b.{suffix}", "content": "x"})


async def test_markdown_becomes_a_word_document(make_app):
    app = make_app()
    home = ensure_workspace(app.home.root)
    content = ("# Notice\n\nPlease **read** *this* [page](https://example.org).\n\n- tea\n- cake\n\n1. one\n\ntext\n\n"
               "1. again\n\n| Day | Food |\n|---|---|\n| Mon | soup |\n")
    answer = await files(app, {"action": "write", "path": "n.docx", "content": content})
    assert answer.startswith("ok: wrote n.docx") and "P2=Please read this page (https://example.org)." in answer
    assert "T1.B2=soup" in answer
    out = Document(home / "n.docx")
    assert [p.style.name for p in out.paragraphs] == [
        "Heading 1", "Normal", "List Bullet", "List Bullet", "List Number", "Normal", "List Number",
    ]
    runs = {run.text: run for run in out.paragraphs[1].runs}
    assert runs["read"].bold and runs["this"].italic
    numbers = [p._p.pPr.numPr.numId.val for p in out.paragraphs if p.style.name == "List Number"]
    assert numbers[0] != numbers[1]  # the second list starts again at 1
    assert out.tables[0].rows[0].cells[0].paragraphs[0].runs[0].bold
    # Only his own, untouched document is written again.
    assert (await files(app, {"action": "write", "path": "n.docx", "content": "# New"})).startswith("ok:")
    (home / "n.docx").write_bytes(docx_bytes())
    assert "already exists" in await files(app, {"action": "write", "path": "n.docx", "content": "# Again"})


# ---- new workbooks -----------------------------------------------------------------------------------------------------


async def test_csv_becomes_a_workbook_with_real_values(make_app):
    app = make_app()
    home = ensure_workspace(app.home.root)
    content = ('## Hours\nDay,Start,Hours,Note\n2026-05-01,0830,8,"tea, then work"\n2026-05-02,0900,6.5,\nTotal,,=SUM(C2:C3),\n'
               "## Sum\nTotal hours\n\"=ROUND(Hours!C4*2,0)\"\n")
    answer = await files(app, {"action": "write", "path": "h.xlsx", "content": content})
    assert answer.startswith("ok: wrote h.xlsx") and "A2=2026-05-01 Fri | B2=0830 | C2=8" in answer
    assert "(now 14.5)" in answer
    book = load_workbook(home / "h.xlsx")
    sheet = book["Hours"]
    assert book.sheetnames == ["Hours", "Sum"] and sheet.freeze_panes == "A2" and sheet["A1"].font.bold
    assert (sheet["A2"].value, sheet["B2"].value, sheet["C3"].value, sheet["D2"].value) == (
        datetime(2026, 5, 1), "0830", 6.5, "tea, then work")
    assert sheet["A2"].number_format == "d mmm yyyy" and sheet.column_dimensions["D"].width >= 15


@pytest.mark.parametrize("cell", [
    '=HYPERLINK("http://example.org")', '=WEBSERVICE("http://example.org")', "=cmd|'/c x'!A1", "=[1]Sheet1!A1",
    "='[x.xlsx]a'!A1", "=Other!A1", "=DDE(1)", "=IMPORTDATA(A1)", "=myName+1", "=SUM(A1)+INDIRECT(B1)", "=", "=SUM(A1", "=A1)+(B1",
])
async def test_a_formula_that_could_reach_out_is_refused(make_app, cell):
    app = make_app()
    home = ensure_workspace(app.home.root)
    quoted = '"' + cell.replace('"', '""') + '"'
    answer = await files(app, {"action": "write", "path": "x.xlsx", "content": f"a\n{quoted}\n"})
    assert answer.startswith("error: ") and not (home / "x.xlsx").exists(), answer


@pytest.mark.parametrize("cell", ['=IF(A2>0,"yes","no")', "=A2*(1+B2)%", '=COUNTIF(A2:A9,">0")', "=AVERAGE('My sheet'!A2:B3)"])
async def test_the_short_list_of_formulas_is_allowed(make_app, cell):
    app = make_app()
    quoted = '"' + cell.replace('"', '""') + '"'
    content = f"## My sheet\na,b\n{quoted},1\n"
    assert (await files(app, {"action": "write", "path": "x.xlsx", "content": content})).startswith("ok:")


# ---- PDF forms, and joining and splitting ----------------------------------------------------------------------------------


async def test_a_pdf_form_lists_fields_fills_each_kind_and_reads_back(make_app):
    app = make_app()
    data = form_pdf()
    home = put(app, "f.pdf", data)
    text = await files(app, {"action": "read", "path": "f.pdf"})
    for line in ("full_name=", "agree [tick]=false", "size [one of: S, M]=", "colour [one of: red, blue]="):
        assert line in text
    assert 'action "fill"' in text
    values = {"full_name": "Alex Tan", "agree": True, "size": "M", "colour": "blue"}
    answer = await files(app, fill("f.pdf", values, to="g.pdf"))
    assert answer.startswith("ok: filled in g.pdf (4 fields changed)") and "colour [one of: red, blue]=blue" in answer
    assert (home / "f.pdf").read_bytes() == data
    out = PdfReader(home / "g.pdf")
    got = out.get_fields()
    assert (got["full_name"]["/V"], got["agree"]["/V"], got["size"]["/V"], got["colour"]["/V"]) == (
        "Alex Tan", "/Yes", "M", "/blue")
    widgets = [annot.get_object() for annot in out.pages[0]["/Annots"]]
    assert widgets[0]["/AP"]["/N"].get_data()  # drawn, so a viewer that draws nothing itself shows it
    assert [widget.get("/AS") for widget in widgets if "/AS" in widget] == ["/Yes", "/Off", "/blue"]
    off = await files(app, {"action": "fill", "path": "g.pdf", "cells": {"agree": False}})
    assert off.startswith("ok:") and PdfReader(home / "g.pdf").get_fields()["agree"]["/V"] == "/Off"


@pytest.mark.parametrize(("data", "cells", "why"), [
    (form_pdf, {"size": "XL"}, "takes only: S, M"), (form_pdf, {"colour": "green"}, "takes only: red, blue"),
    (form_pdf, {"agree": "maybe"}, "tick box"), (form_pdf, {"nope": "x"}, "There is no field"),
    (form_pdf, {}, "cells must say"), (lambda: pages_pdf(1), {"a": "x"}, "no form fields"),
    (lambda: form_pdf(sig=True), {"full_name": "x"}, "signed"),
    (lambda: form_pdf(password="secret"), {"full_name": "x"}, "password-protected"),
])
async def test_a_pdf_fill_that_would_damage_is_refused(make_app, data, cells, why):
    app = make_app()
    home = put(app, "f.pdf", data())
    answer = await files(app, fill("f.pdf", cells, to="g.pdf"))
    assert answer.startswith("error: ") and why in answer, answer
    assert not (home / "g.pdf").exists()


async def test_pdfs_are_joined_and_split_in_the_order_asked(make_app):
    app = make_app()
    home = put(app, "a.pdf", pages_pdf(5))
    put(app, "b.pdf", pages_pdf(2))
    answer = await files(app, {"action": "combine", "parts": ["b.pdf", "a.pdf:5,1-2"], "to": "c.pdf"})
    assert answer.startswith("ok: made c.pdf (5 pages)")
    assert [int(page.mediabox.width) for page in PdfReader(home / "c.pdf").pages] == [100, 101, 104, 100, 101]
    assert (await files(app, {"action": "combine", "parts": ["c.pdf:2-3"], "to": "c.pdf"})).startswith("ok:")
    assert len(PdfReader(home / "c.pdf").pages) == 2
    assert "already exists" in await files(app, {"action": "combine", "parts": ["b.pdf"], "to": "a.pdf"})


@pytest.mark.parametrize(("parts", "to", "why"), [
    (["a.pdf:3"], "c.pdf", "has 2 pages"), (["a.pdf:2-1"], "c.pdf", "not among them"), (["a.pdf:x"], "c.pdf", ".pdf"),
    (["a.pdf:0"], "c.pdf", "not among them"), ([], "c.pdf", "needs"), (["a.pdf"], "c.txt", ".pdf"),
    (["missing.pdf"], "c.pdf", "Not found"), (["locked.pdf"], "c.pdf", "password"), (["signed.pdf"], "c.pdf", "signed"),
])
async def test_a_bad_combine_writes_nothing(make_app, parts, to, why):
    app = make_app()
    home = put(app, "a.pdf", pages_pdf(2))
    put(app, "locked.pdf", form_pdf(password="secret"))
    put(app, "signed.pdf", form_pdf(sig=True))
    answer = await files(app, {"action": "combine", "parts": parts, "to": to})
    assert answer.startswith("error: ") and why in answer, answer
    assert not (home / "c.pdf").exists()


async def test_a_split_needs_no_folder_and_no_new_name(make_app):
    app = make_app()
    put(app, "inbox/minutes.pdf", pages_pdf(3))
    home = put(app, "shared/open.pdf", pages_pdf(2))
    assert "ok: made inbox/minutes_pages_2-3.pdf (2 pages)" in await files(app, {"action": "combine", "parts": ["minutes.pdf:2-3"]})
    assert "ok: made inbox/open_combined.pdf" in await files(app, {"action": "combine", "parts": ["open.pdf", "minutes.pdf"]})
    assert [each.name for each in (home / "shared").iterdir()] == ["open.pdf"]  # others read that folder
    put(app, "twice/minutes.pdf", pages_pdf(1))
    assert "Not found" in await files(app, {"action": "combine", "parts": ["minutes.pdf"]})


async def test_a_total_that_was_typed_out_becomes_a_sum(make_app):
    app = make_app()
    home = put(app, "x.txt", b"x")
    await files(app, {"action": "write", "path": "b.xlsx", "content": "Item,Cost,Days\nBed,10.5,2\nFood,20,3\nTotal,30.5,6"})
    sheet = load_workbook(home / "b.xlsx").active
    assert [cell.value for cell in sheet[4]] == ["Total", "=SUM(B2:B3)", 6]  # six is not two and three
    await files(app, {"action": "write", "path": "c.xlsx", "content": "Item,Days\nBed,2\nFood,3\nTrain,5"})
    assert load_workbook(home / "c.xlsx").active["B4"].value == 5


@pytest.mark.parametrize(("text", "value", "shape"), [
    ("$80", 80, '"$"#,##0'), ("S$1,200.50", 1200.5, '"S$"#,##0.00'), ("-$5", -5, '"$"#,##0'), ("€0.99", 0.99, '"€"#,##0.00'),
    ("12,000", 12000, "#,##0"), ("25%", 0.25, "0%"), ("0830", "0830", "General"), ("1,2", "1,2", "General"),
    ("$80 each", "$80 each", "General"), ("80", 80, "General"),
])
async def test_money_and_shares_are_numbers_in_a_new_workbook(text, value, shape):
    made, _ = await workspace.make_sheet(f'Who,Paid\nAlex,"{text}"\n')
    cell = load_workbook(BytesIO(made)).active["B2"]
    assert (cell.value, cell.number_format) == (value, shape)


async def test_a_total_of_money_is_a_sum_shown_as_money():
    made, _ = await workspace.make_sheet("Who,Owes\nAlex,$80\nSam,$80\nTotal,$160")
    cell = load_workbook(BytesIO(made)).active["B4"]
    assert (cell.value, cell.number_format) == ("=SUM(B2:B3)", '"$"#,##0')


async def test_a_pdf_form_warns_of_letters_a_viewer_may_leave_out(make_app):
    app = make_app()
    put(app, "f.pdf", form_pdf())
    assert "may not show" in await files(app, fill("f.pdf", {"full_name": "陈美玲"}, to="a.pdf"))
    assert "may not show" not in await files(app, fill("f.pdf", {"full_name": "Zoë"}, to="b.pdf"))


async def test_a_csv_nobody_asked_for_points_to_a_workbook(make_app):
    order = {"action": "write", "path": "a.csv", "content": "a,b\n1,2\n"}
    assert ".xlsx" in await files(make_app(), order)


async def test_a_second_write_finds_the_document_just_made(make_app):
    app = make_app()
    home = ensure_workspace(app.home.root)
    here = ctx(app)
    for order, words in (({"path": "a.docx"}, "one"), ({"to": "a.docx"}, "two"), ({}, "three")):
        said = await OWNER_FILES_TOOL.handler({"action": "write", "content": words, **order}, here)
        assert said.startswith("ok: wrote a.docx"), said
        assert Document(home / "a.docx").paragraphs[0].text == words
    assert (await files(app, {"action": "write", "content": "four"})).startswith("error: ")  # nothing made in that turn
    assert (await files(app, {"action": "write", "content": "x", "to": "notes.md"})).startswith("error: ")  # text files keep their rule


async def test_a_move_or_send_without_a_path_means_the_file_just_made(make_app):
    app = make_app()
    home = put(app, "inbox/a.pdf", pages_pdf(3))
    here = ctx(app)

    async def call(**args):
        return await OWNER_FILES_TOOL.handler(args, here)

    assert (await call(action="move", to="b.pdf")).startswith("error: ")  # nothing made yet
    assert (await call(action="combine", parts=["inbox/a.pdf:2-3"])).startswith("ok: made inbox/a_pages_2-3.pdf")
    assert await call(action="move", to="inbox/b.pdf") == "ok: moved inbox/a_pages_2-3.pdf to inbox/b.pdf"
    assert await call(action="send") == "ok: sent b.pdf in this chat"
    assert (home / "inbox/a.pdf").exists()
    assert (await call(action="delete")).startswith("error: ")  # deleting always needs its name


def test_a_new_name_can_follow_the_pages():
    fields = list(OWNER_FILES_TOOL.schema["properties"])
    assert fields.index("parts") < fields.index("to") < fields.index("cells")


async def test_lines_written_apart_stay_apart():
    made, _ = await workspace.make_document("Thank you.\n\nBest regards,\nAlex\nUnit 1")
    assert Document(BytesIO(made)).paragraphs[1].text == "Best regards,\nAlex\nUnit 1"


# ---- documents turned into PDFs ----------------------------------------------------------------------------------------


@pytest.fixture
def drawn(monkeypatch):
    """What was given to the container (dom.previews), which answers each time with a PDF of three pages, or fails."""
    given = []

    async def pdf(self, suffix, data):
        given.append((suffix, data))
        if drawn.fails:
            raise Failed(drawn.fails)
        return pages_pdf(3)

    drawn = SimpleNamespace(given=given, fails=None)
    monkeypatch.setattr("dom.previews.Previews.pdf", pdf)
    return drawn


async def test_markdown_becomes_a_pdf_that_can_be_written_again(make_app, drawn):
    app = make_app()
    home = ensure_workspace(app.home.root)
    order = {"action": "write", "path": "letter.pdf", "content": "# Notice\n\nDear Alex,"}
    said = await files(app, order)
    assert said.startswith("ok: wrote letter.pdf") and "Dear Alex," in said
    assert (home / "letter.pdf").read_bytes().startswith(b"%PDF-")
    (suffix, document), = drawn.given
    assert suffix == ".docx" and Document(BytesIO(document)).paragraphs[0].text == "Notice"
    assert (await files(app, order)).startswith("ok: ")  # his own, so he may replace it
    put(app, "theirs.pdf", pages_pdf(1))
    assert "already exists" in await files(app, {**order, "path": "theirs.pdf"})


async def test_office_files_are_turned_into_pdfs_and_joined(make_app, drawn):
    app = make_app()
    home = put(app, "inbox/letter.docx", docx_bytes())
    put(app, "inbox/scan.pdf", pages_pdf(1))
    assert "made inbox/letter.pdf (3 pages)" in await files(app, {"action": "combine", "parts": ["letter.docx"]})
    joined = await files(app, {"action": "combine", "parts": ["inbox/letter.docx:2", "inbox/scan.pdf"], "to": "all.pdf"})
    assert "made all.pdf (2 pages)" in joined and [suffix for suffix, _ in drawn.given] == [".docx", ".docx"]
    widths = [page.mediabox.width for page in PdfReader(BytesIO(pages_pdf(3))).pages]
    assert [page.mediabox.width for page in PdfReader(home / "all.pdf").pages] == [widths[1], widths[0]]
    assert "made inbox/letter_pages_1.pdf" in await files(app, {"action": "combine", "parts": ["letter.docx:1"]})
    assert (home / "inbox/letter.docx").read_bytes() == drawn.given[0][1]


@pytest.mark.parametrize("why", sorted({*FAILURES, *MISSING}))
async def test_a_pdf_that_cannot_be_made_says_why_and_saves_nothing(make_app, drawn, why):
    app = make_app()
    drawn.fails = why
    home = put(app, "a.docx", docx_bytes())
    for order in ({"action": "write", "path": "b.pdf", "content": "hi"}, {"action": "combine", "parts": ["a.docx"], "to": "b.pdf"}):
        assert await files(app, order) == f"error: Nothing was saved. {NO_PDF[why]}"
    assert not (home / "b.pdf").exists()


# ---- PowerPoint ---------------------------------------------------------------------------------------------------------

_NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
       'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
_RELS = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'


def _rel(number, kind, target, mode=""):
    return (f'<Relationship Id="r{number}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            f'{kind}" Target="{target}"{mode}/>')


def _shape(text, kind=""):
    holder = f'<p:nvSpPr><p:nvPr><p:ph type="{kind}"/></p:nvPr></p:nvSpPr>' if kind else ""
    return f"<p:sp>{holder}<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"


def pptx_bytes(**extra) -> bytes:
    cell = "<a:tc><a:txBody><a:p><a:r><a:t>{}</a:t></a:r></a:p></a:txBody></a:tc>"
    table = ("<p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr>" + cell.format("Day") + cell.format("Food")
             + "</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>")
    parts = {
        "ppt/presentation.xml": f'<p:presentation {_NS}><p:sldIdLst><p:sldId id="256" r:id="r1"/></p:sldIdLst></p:presentation>',
        "ppt/_rels/presentation.xml.rels": _RELS.format(_rel(1, "slide", "slides/slide1.xml")),
        "ppt/slides/slide1.xml": f'<p:sld {_NS}><p:cSld><p:spTree>{_shape("Lunch plan")}{table}</p:spTree></p:cSld></p:sld>',
        "ppt/slides/_rels/slide1.xml.rels": _RELS.format(
            _rel(1, "notesSlide", "../notesSlides/notesSlide1.xml")
            + _rel(2, "image", "http://example.invalid/x.png", ' TargetMode="External"')),
        "ppt/notesSlides/notesSlide1.xml": f'<p:notes {_NS}>{_shape("say hello", "body")}{_shape("1", "sldNum")}</p:notes>',
        **{name.replace("__", "/"): value for name, value in extra.items()},
    }
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as package:
        for name, content in parts.items():
            package.writestr(name, content)
    return out.getvalue()


async def test_a_presentation_reads_slide_by_slide(make_app):
    app = make_app()
    put(app, "s.pptx", pptx_bytes())
    text = await files(app, {"action": "read", "path": "s.pptx"})
    assert "## Slide 1\nLunch plan\nDay | Food\nnotes: say hello" in text
    assert "fill" in await files(app, {"action": "fill", "path": "s.pptx", "cells": {"A1": "x"}})


# ---- hostile files ---------------------------------------------------------------------------------------------------------

_BOMB = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
         "<x>&b;</x>")


@pytest.mark.parametrize(("name", "data"), [
    ("a.docx", lambda: with_parts(docx_bytes(), word__extra_xml=b"0" * 90_000_000)),
    ("a.pptx", lambda: pptx_bytes(ppt__big_xml=b"0" * 90_000_000)),
])
async def test_a_file_that_unpacks_too_large_is_refused(make_app, name, data):
    app = make_app()
    put(app, name, data())
    assert "too large" in await files(app, {"action": "read", "path": name})


async def test_a_file_with_too_many_parts_is_refused(make_app):
    app = make_app()
    put(app, "s.pptx", pptx_bytes(**{f"ppt__p{n}": b"x" for n in range(3_100)}))
    assert "too large" in await files(app, {"action": "read", "path": "s.pptx"})


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("name", ["a.docx", "a.pptx", "a.xlsx"])
async def test_xml_that_declares_entities_is_never_parsed(make_app, name, encoding):
    bomb = _BOMB.encode(encoding)
    if name == "a.docx":
        data = with_parts(docx_bytes(), **{"word__bomb.xml": bomb})
    elif name == "a.pptx":
        data = pptx_bytes(**{"ppt__slides__slide2.xml": bomb})
    else:
        from test_workbooks import form

        data = with_parts(form(), **{"xl__bomb.xml": bomb})
    app = make_app()
    put(app, name, data)
    assert "Office never writes" in await files(app, {"action": "read", "path": name})


@pytest.mark.parametrize("name", ["a.docx", "a.pptx"])
async def test_a_broken_office_file_is_a_clear_refusal(make_app, name):
    app = make_app()
    put(app, name, b"PK\x03\x04 nothing")
    assert "could not open" in await files(app, {"action": "read", "path": name})


async def test_a_word_file_that_points_outside_is_read_without_going_there(make_app):
    app = make_app()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = f"http://127.0.0.1:{listener.getsockname()[1]}/t.dotx"

        def build(document):
            kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate"
            document.part.relate_to(address, kind, is_external=True)

        put(app, "a.docx", docx_bytes(build))
        assert "P2=Dear Sir" in await files(app, {"action": "read", "path": "a.docx"})
        listener.settimeout(0.2)
        with pytest.raises(TimeoutError):
            listener.accept()


# ---- restarts, and who may do what ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("action", "verb"), [("write", "wrote"), ("fill", "filled in"), ("combine", "made")])
def test_a_restart_knows_what_a_cut_off_document_call_did(tmp_path, action, verb):
    tree = workspace.workspace(tmp_path)
    tree.write_bytes("a.pdf", b"new")
    noted = {"path": "a.pdf", "old": None, "digest": digest(b"new")}
    done = _read_file_effect(tree, action, noted)
    assert done.kind == "done" and verb in done.line
    assert _read_file_effect(tree, action, {**noted, "digest": digest(b"other")}).kind == "unclear"


async def test_new_documents_are_noted_before_they_are_saved(make_app, monkeypatch):
    from dom.store.store import TURN_EFFECT

    app = make_app()
    ensure_workspace(app.home.root)
    noted = []

    async def checkpoint(tool, value):
        noted.append(value)

    monkeypatch.setattr(app.store, "checkpoint_effect", checkpoint)
    token = TURN_EFFECT.set(1)
    try:
        assert (await files(app, {"action": "write", "path": "n.docx", "content": "# Hi"})).startswith("ok:")
    finally:
        TURN_EFFECT.reset(token)
    assert noted[0]["pending"] and noted[0]["path"] == "n.docx" and noted[0]["digest"] and noted[1] == {"line": "ok: wrote n.docx"}


async def test_new_documents_stay_out_of_shared_and_chats_only_read(make_app):
    app = make_app()
    home = put(app, "a.pdf", pages_pdf(1))
    put(app, "shared/menu.docx", docx_bytes())
    for args in ({"action": "write", "path": "shared/x.docx", "content": "a"},
                 {"action": "combine", "parts": ["a.pdf"], "to": "shared/x.pdf"},
                 fill("shared/menu.docx", {"P2": "x"}, to="shared/y.docx")):
        assert "looks like the owner's own file" in await files(app, args)
    assert sorted(path.name for path in (home / "shared").iterdir()) == ["menu.docx"]
    app.config = app.config.model_copy(update={"workspace": app.config.workspace.model_copy(update={"share_with_chats": True})})
    read = await files(app, {"action": "read", "path": "menu.docx"}, chat=GROUP, scope="group")
    assert "P2=Dear Sir" in read and "fill" not in read
    for action in ("fill", "combine", "write"):
        answer = await files(app, {"action": action, "path": "menu.docx"}, chat=GROUP, scope="group")
        assert "action must be one of list, read" in answer


async def test_word_fill_handles_empty_text_runs(make_app):
    from docx.oxml.parser import OxmlElement

    def build(document):
        p = document.add_paragraph()
        for _ in range(2):
            run = OxmlElement("w:r")
            run.append(OxmlElement("w:t"))
            p._p.append(run)

    app = make_app()
    home = put(app, "empty_run.docx", docx_bytes(build))
    result = await files(app, fill("empty_run.docx", {"P3": "Alex"}, to="filled.docx"))
    assert result.startswith("ok: filled in"), result
    assert Document(home / "filled.docx").paragraphs[-1].text == "Alex"
