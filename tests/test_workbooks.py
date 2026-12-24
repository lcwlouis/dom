"""Excel forms in the workspace: read, filled in under a new name, checked, and sent to the owner (dom.sheet_worker,
dom.files_tools). The form is made up: a monthly sheet with a logo, a drop-down, dates and a total that starts a row late."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image
from openpyxl.worksheet.datavalidation import DataValidation
from PIL import Image as Picture

from dom import workspace
from dom.files_tools import _read_file_effect
from dom.workspace import WorkspaceError, ensure_workspace
from test_agent import call, reply, said, tool_result
from test_file_edits import started
from test_turn_effects import Model, sent_texts, use
from test_workspace import files
from dom.telegram import handlers
from tghelpers import GROUP, OWNER, drain_dispatch, tg

FORM = "inbox/hours_nov.xlsx"
NEXT = "inbox/hours_dec.xlsx"
# Rows 4 to 6: one day each. The total in D8 starts at row 5, as a real form's did, and misses the 1st.
DECEMBER = {
    "B1": "DECEMBER", "A4:D4": ["2026-12-01", "Working", 1, 8.5], "A5:D5": ["2026-12-02", "Leave", "", ""],
    "A6:D6": ["2026-12-03", "Working", 1, 8.5],
}


def form(**extra) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Hours"
    sheet["A1"], sheet["B1"] = "Month", "NOVEMBER"
    sheet.append([])
    sheet.append(["Date", "Category", "Break", "Hours"])
    for number, (kind, *rest) in enumerate((("Weekend",), ("Working", 1, 8.5), ("Working", 1, 8)), start=4):
        sheet.append([datetime(2026, 11, number - 3), kind, *rest])
        sheet.cell(number, 1).number_format = "dd-mmm-yy"
    sheet["C8"], sheet["D8"] = "Total", "=SUM(D5:D6)"
    sheet["A9"], sheet["B9"] = "Signed", datetime(2026, 11, 30)
    sheet.merge_cells("A11:C11")
    sheet["A11"] = "I certify these hours"
    lists = book.create_sheet("Lists")
    lists.sheet_state = "hidden"
    for row, kind in enumerate(("Working", "Leave", "Weekend"), start=1):
        lists.cell(row, 1, kind)
    rule = DataValidation(type="list", formula1="Lists!$A$1:$A$3")
    rule.add("B4:B6")
    sheet.add_data_validation(rule)
    logo = BytesIO()
    Picture.new("RGB", (8, 8), "teal").save(logo, "PNG")
    sheet.add_image(Image(logo), "F1")
    for cell, value in extra.items():
        sheet[cell] = value
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def with_form(app, data=None):
    home = ensure_workspace(app.home.root)
    (home / "inbox").mkdir(exist_ok=True)
    (home / FORM).write_bytes(data or form())
    return home


def fill(cells=None, **more):
    return {"action": "fill", "path": FORM, "to": NEXT, "cells": DECEMBER if cells is None else cells, **more}


async def test_a_form_is_read_with_its_dates_choices_and_totals(make_app):
    app = make_app()
    with_form(app)
    text = await files(app, {"action": "read", "path": FORM})
    assert "choices for B4:B6: Working, Leave, Weekend" in text
    assert "A5=2026-11-02 Mon | B5=Working | C5=1 | D5=8.5" in text
    assert "D8=SUM(D5:D6) (now 16.5)" in text  # the 1st was a Sunday: nothing left out yet
    assert "## Lists (hidden)" in text and 'action "fill"' in text


async def test_filling_makes_a_new_file_and_says_what_is_still_wrong(make_app):
    app = make_app()
    home = with_form(app)
    before = (home / FORM).read_bytes()
    said_back = await files(app, fill())
    assert said_back.startswith(f"ok: filled in {NEXT} (")
    assert "A4=2026-12-01 Tue | B4=Working | C4=1 | D4=8.5" in said_back
    assert "(now 8.5, but it leaves out D4)" in said_back
    assert "dated in another month:\nA9=Signed | B9=2026-11-30 Mon" in said_back
    assert (home / FORM).read_bytes() == before

    # The same file again, now that it is his own work.
    fixed = await files(app, {"action": "fill", "path": NEXT, "cells": {"D8": "=SUM(D4:D6)", "B9": "2026-12-31"}})
    assert "(now 17)" in fixed and "it leaves out" not in fixed and "in another month" not in fixed
    book = load_workbook(home / NEXT)
    sheet = book["Hours"]
    assert (sheet["B1"].value, sheet["B9"].value, sheet["C5"].value) == ("DECEMBER", datetime(2026, 12, 31), None)
    assert sheet["A4"].number_format == "dd-mmm-yy" and sheet["A11"].value == "I certify these hours"
    assert len(sheet._images) == 1 and book["Lists"].sheet_state == "hidden" and book.calculation.fullCalcOnLoad
    assert [str(rule.sqref) for rule in sheet.data_validations.dataValidation] == ["B4:B6"]


@pytest.mark.parametrize(("cells", "why"), [
    ({"B4": "Holiday"}, "takes only: Working, Leave, Weekend"), ({"A4": "2026-02-30"}, "not a real date"),
    ({"D8": 40}, "holds a formula"), ({"A1": "=HYPERLINK(1)"}, "plain total"), ({"B11": "x"}, "merged cell"),
    ({"A4:D4": [1]}, "4 cells but 1 values"), ({"A4:B5": [1]}, "one row or one column"), ({"nope": 1}, "not a cell"),
    ({"A4": 1, "A4:B4": [1, 2]}, "sets too"), ({}, "cells must say"), ("D9", "cells must say"), ({"A1": ["x"]}, "text, a number"),
])
async def test_a_wrong_entry_saves_nothing(make_app, cells, why):
    app = make_app()
    home = with_form(app)
    answer = await files(app, fill(cells))
    assert answer.startswith("error: ") and why in answer and not (home / NEXT).exists()


async def test_the_owners_form_and_other_files_are_never_replaced(make_app):
    app = make_app()
    home = with_form(app)
    before = (home / FORM).read_bytes()
    assert "original form" in await files(app, fill(to=FORM))
    (home / NEXT).write_bytes(b"his own")
    assert "exists" in await files(app, fill()) and (home / NEXT).read_bytes() == b"his own"
    (home / NEXT).unlink()
    await files(app, fill())
    (home / NEXT).write_bytes(form())  # he changed it himself since
    assert "original form" in await files(app, {"action": "fill", "path": NEXT, "cells": {"B1": "MAY"}})
    assert (home / FORM).read_bytes() == before
    assert "Excel files" in await files(app, fill(to="inbox/hours_dec.csv"))


async def test_a_form_with_parts_that_would_be_lost_is_refused(make_app):
    from zipfile import ZipFile

    data = BytesIO(form())
    with ZipFile(data, "a") as package:
        package.writestr("xl/vbaProject.bin", b"macro")
    app = make_app()
    home = with_form(app, data.getvalue())
    assert "parts I would lose" in await files(app, fill()) and not (home / NEXT).exists()


async def test_a_file_that_is_no_workbook_or_unpacks_too_large(monkeypatch):
    for data in (b"not a zip", b""):
        with pytest.raises(WorkspaceError, match="could not open that workbook"):
            await workspace._sheet_text(data, 100)
    from zipfile import ZIP_DEFLATED, ZipFile

    bomb = BytesIO()
    with ZipFile(bomb, "w", ZIP_DEFLATED) as package:
        package.writestr("xl/workbook.xml", b"0" * 70_000_000)
    with pytest.raises(WorkspaceError, match="too large"):
        await workspace._sheet_text(bomb.getvalue(), 100)


# ---- sending, and who may read it ----------------------------------------------------------------------------------------


async def test_a_file_is_sent_to_the_owner_with_a_link(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"public_url": "https://dash.example"})})
    with_form(app)
    assert await files(app, {"action": "send", "path": FORM}) == "ok: sent hours_nov.xlsx in this chat"
    [(_, chat, (name, _), options)] = app.bot.of("document")
    [[button]] = options["reply_markup"].inline_keyboard
    assert (chat, name, button.url) == (OWNER, "hours_nov.xlsx", "https://dash.example/app/work/files?path=inbox")
    assert "error" in await files(app, {"action": "send", "path": "../.env"}) and len(app.bot.of("document")) == 1


@pytest.mark.parametrize(("error", "words"), [
    (TelegramBadRequest(method=None, message="no"), "was not sent"),
    (TelegramNetworkError(method=None, message="gone"), "may have arrived"),
])
async def test_a_file_that_did_not_arrive_is_not_called_sent(make_app, monkeypatch, error, words):
    app = make_app()
    with_form(app)

    async def refuse(*args, **kw):
        raise error

    async def at_once(_):
        pass

    monkeypatch.setattr(app.bot, "send_document", refuse)
    monkeypatch.setattr(app, "sleep", at_once)
    answer = await files(app, {"action": "send", "path": FORM})
    assert answer.startswith("error: ") and words in answer


async def test_the_owners_files_stay_out_of_shared(make_app):
    app = make_app()
    home = with_form(app)
    for args in (fill(to="shared/hours.xlsx"), {"action": "write", "path": "shared/leave.csv", "content": "a"},
                 {"action": "write", "path": "./shared/leave.csv", "content": "a"},
                 {"action": "move", "path": FORM, "to": "shared/hours.xlsx"}):
        assert "looks like the owner's own file" in await files(app, args)
    assert not [path for path in (home / "shared").rglob("*") if path.is_file()]
    assert (await files(app, {"action": "write", "path": "shared/menu.md", "content": "a", "share": True})).startswith("ok:")
    assert (await files(app, {"action": "move", "path": "shared/menu.md", "to": "shared/lunch.md"})).startswith("ok:")


async def test_groups_get_neither_action(make_app):
    from dom.files_tools import SHARED_FILES_TOOL

    assert SHARED_FILES_TOOL.schema["properties"]["action"]["enum"] == ["list", "read"]
    app = make_app()
    app.config = app.config.model_copy(update={"workspace": app.config.workspace.model_copy(update={"share_with_chats": True})})
    with_form(app)
    for action in ("fill", "send"):
        assert "action must be one of list, read" in await files(app, {"action": action, "path": FORM}, chat=GROUP, scope="group")


# ---- a whole turn ----------------------------------------------------------------------------------------------------------


async def test_the_next_months_form_from_the_last_one(make_app):
    app, tree = await started(make_app)
    home = with_form(app)

    def do(args):
        return reply(tool_calls=[call("files", args)])

    model = Model(
        do({"action": "read", "path": FORM}), do(fill()),
        do({"action": "fill", "path": NEXT, "cells": {"D8": "=SUM(D4:D6)", "B9": "2026-12-31"}}),
        do({"action": "send", "path": NEXT}), reply(said("here's december, 17 hours. check it before you sign.")),
    )
    use(app, model)
    await handlers.handle_message(app, tg(OWNER, OWNER, text="can you do the dec one? on leave the 2nd", msg_id=1))
    await drain_dispatch(app.dispatch)
    assert "it leaves out D4" in tool_result(model.requests[2])
    assert tool_result(model.requests[4]) == "ok: sent hours_dec.xlsx in this chat"
    assert [name for _, _, (name, _), _ in app.bot.of("document")] == ["hours_dec.xlsx"]
    assert sent_texts(app) == ["here's december, 17 hours. check it before you sign."]
    assert load_workbook(home / NEXT)["Hours"]["D8"].value == "=SUM(D4:D6)"
    assert await app.store.turn_effects(OWNER) == []


def test_a_restart_knows_what_a_cut_off_call_did(tmp_path):
    tree = workspace.workspace(tmp_path)
    from dom.turn_effects import digest

    tree.write_bytes("a.xlsx", b"new")
    filled = {"path": "a.xlsx", "old": None, "digest": digest(b"new")}
    assert _read_file_effect(tree, "fill", filled).kind == "done"
    assert _read_file_effect(tree, "fill", {**filled, "digest": digest(b"other")}).kind == "unclear"
    assert _read_file_effect(tree, "send", {"path": "a.xlsx"}).kind == "unclear"
