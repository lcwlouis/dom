"""Read or fill an Excel workbook in a process of its own, with memory and CPU limits (dom/workspace.py starts it).

A workbook is untrusted input from a chat, like a PDF (dom/pdf_worker.py): the parent sends it on stdin, a wall-clock
timeout kills this process, and the limits below stop a runaway earlier. It imports nothing from Dom.

Usage: python sheet_worker.py read <characters wanted>: stdin is the workbook, stdout its text.
       python sheet_worker.py fill: stdin and stdout are each a line of JSON, then a workbook. The JSON in is
       {"cells": {"D9": value, "C14:J14": [values]}, "sheet": name or null}; out,
       {"sheet", "changed", "rows", "old", "short"}: the last two name cells still to look at.
Exit 0: done; 3: nothing in it; 5: could not be read; 6: refused, with the reason on stdout.
"""

import json
import re
import sys
from datetime import date, datetime, time
from io import BytesIO
from zipfile import ZipFile

MEMORY_BYTES = 512 * 1024 * 1024
CPU_SECONDS = 20
MAX_UNPACKED = 60_000_000  # bytes a workbook may unpack to
MAX_ROWS = 5_000  # rows shown of a sheet
MAX_CELLS = 2_000  # cells one fill may set
MAX_TEXT = 2_000  # characters in one cell
# Parts openpyxl would drop on saving: a form that has them is refused, never handed back without them.
UNKEPT = re.compile(r"vbaProject|/ctrlProps/|/activeX/|/embeddings/|_xmlsignatures/|/diagrams/|/slicers/|/threadedComments/", re.I)
SHAPES = re.compile(rb"<(?:xdr:)?(?:sp|grpSp|cxnSp)[ >]")
REF = re.compile(r"\$?([A-Z]{1,3})\$?([1-9]\d{0,6})(?::\$?([A-Z]{1,3})\$?([1-9]\d{0,6}))?")
DAY = re.compile(r"(\d{4}-\d\d-\d\d)(?: ([A-Za-z]{3})[a-z]*)?")  # a date as it is read out, weekday and all
NUMBER = re.compile(r"-?(?:0|[1-9]\d{0,14})(?:\.\d{1,10})?")  # not 0830 or a long card number: those are text
SUM = re.compile(r"=SUM\((\$?[A-Z]{1,3}\$?\d{1,7}:\$?[A-Z]{1,3}\$?\d{1,7})\)", re.I)


class Refused(Exception):
    pass


def limit() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ImportError, ValueError, OSError):
        pass  # not every platform enforces both; the parent's wall-clock kill still applies


def opened(data, *, values=False):
    from openpyxl import load_workbook

    with ZipFile(BytesIO(data)) as package:
        if sum(item.file_size for item in package.infolist()) > MAX_UNPACKED:
            raise Refused("That workbook is too large to open.")
    return load_workbook(BytesIO(data), data_only=values)


def shown(value) -> str:
    """A cell as Dom reads it. A date says its weekday, so a wrong one stands out."""
    if isinstance(value, datetime) and value.time() == time():
        value = value.date()
    if isinstance(value, datetime):
        return f"{value:%Y-%m-%d %a %H:%M}"
    if isinstance(value, date):
        return f"{value:%Y-%m-%d %a}"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def total(sheet, cached, formula):
    """What a formula comes to: a plain SUM is added up from the cells as they are, any other as Excel last left it."""
    if match := SUM.fullmatch(formula.replace(" ", "")):
        cells = [cell.value for row in sheet[match[1].replace("$", "")] for cell in row]
        if not any(isinstance(value, str) and value.startswith("=") for value in cells):
            return sum(value for value in cells if isinstance(value, (int, float)) and not isinstance(value, bool))
    return cached


def left_out(sheet, formula) -> str:
    """The number right above or below what a SUM down a column adds up, which it misses: a form's total that starts a
    row late is right in one month and short in the next."""
    match = SUM.fullmatch(formula.replace(" ", ""))
    area = REF.fullmatch(match[1].upper()) if match else None
    if area is None or area[1] != area[3]:
        return ""
    top, bottom = sorted((int(area[2]), int(area[4])))
    beside = [f"{area[1]}{number}" for number in (top - 1, bottom + 1) if number > 0]
    missed = [spot for spot in beside if isinstance(sheet[spot].value, (int, float)) and not isinstance(sheet[spot].value, bool)]
    return f", but it leaves out {' and '.join(missed)}" if missed else ""


def row_text(sheet, cached, number) -> str:
    parts = []
    for cell in sheet[number]:
        if (value := cell.value) is None:
            continue
        text = shown(value)
        if isinstance(value, str) and value.startswith("="):
            result = total(sheet, cached[cell.coordinate].value if cached is not None else None, value)
            text = text.removeprefix("=")
            text += (f" (now {shown(result)}" if result is not None else " (worked out when opened") + left_out(sheet, value) + ")"
        parts.append(f"{cell.coordinate}={text}")
    return " | ".join(parts)


def choices(book, sheet) -> list:
    """(the ranges, the values allowed there) for each of the sheet's drop-down lists that can be read."""
    found = {}
    for rule in sheet.data_validations.dataValidation:
        if rule.type != "list" or not rule.formula1:
            continue
        source = str(rule.formula1)
        if source.startswith('"'):
            values = [item.strip() for item in source.strip('"').split(",")]
        else:
            name, _, cells = source.lstrip("=").rpartition("!")
            name = name.strip("'").replace("''", "'")
            cells = cells.replace("$", "")
            if not REF.fullmatch(cells) or (name and name not in book.sheetnames):
                continue
            area = (book[name] if name else sheet)[cells]
            rows = area if isinstance(area, tuple) else ((area,),)
            values = [shown(cell.value) for row in rows for cell in row if cell.value is not None]
        if values:
            found.setdefault(tuple(values), []).append(rule.sqref)
    return [(areas, values) for values, areas in found.items()]


def read(data, wanted) -> str:
    book, cached = opened(data), opened(data, values=True)
    out, size = [], 0
    for sheet in book.worksheets:
        lines = [f"## {sheet.title}" + (" (hidden)" if sheet.sheet_state != "visible" else "")]
        lines += [f"choices for {', '.join(str(area) for area in areas)}: {', '.join(values)}" for areas, values in choices(book, sheet)]
        for number in range(1, min(sheet.max_row, MAX_ROWS) + 1):
            if line := row_text(sheet, cached[sheet.title], number):
                lines.append(line)
                size += len(line) + 1
                if size > wanted:
                    break
        if sheet.max_row > MAX_ROWS:
            lines.append(f"(rows after {MAX_ROWS} are not shown)")
        if len(lines) > 1:
            out.append("\n".join(lines))
        if size > wanted:
            break
    return "\n\n".join(out)


def targets(sheet, cells):
    """(cell, value) for everything `cells` sets; a range takes a list, one value for each of its cells."""
    from openpyxl.utils import column_index_from_string

    if not isinstance(cells, dict) or not cells:
        raise Refused('cells must say what goes where, like {"D9": "DECEMBER", "C14:F14": ["2026-12-01", 830, 1800, "Working"]}.')
    found = {}
    for where, value in cells.items():
        match = REF.fullmatch(str(where).strip().upper())
        if match is None:
            raise Refused(f"{str(where)[:40]!r} is not a cell or a range of cells.")
        left, top = column_index_from_string(match[1]), int(match[2])
        right, bottom = (column_index_from_string(match[3]), int(match[4])) if match[3] else (left, top)
        width, height = right - left + 1, bottom - top + 1
        if width < 1 or height < 1 or (width > 1 and height > 1):
            raise Refused(f"{where} must be one row or one column.")
        values = value if match[3] and isinstance(value, list) else [value]
        if len(values) != width * height:
            raise Refused(f"{where} has {width * height} cells but {len(values)} values were given.")
        for step, item in enumerate(values):
            spot = (top + (step if height > 1 else 0), left + (step if width > 1 else 0))
            if spot in found:
                raise Refused(f"{where} sets a cell that another entry sets too.")
            found[spot] = item
        if len(found) > MAX_CELLS:
            raise Refused(f"Set at most {MAX_CELLS} cells at a time.")
    return [(sheet.cell(*spot), value) for spot, value in found.items()]


def typed(spot, text, before):
    """The date or number `text` spells. Kept as text it would look right in the form and count for nothing in a total."""
    if day := DAY.fullmatch(text):
        try:
            value = datetime.strptime(day[1], "%Y-%m-%d")
        except ValueError:
            raise Refused(f"{spot}: {day[1]} is not a real date.") from None
        if day[2] and day[2].lower() != f"{value:%a}".lower():
            raise Refused(f"{spot}: {day[1]} is a {value:%A}, not {day[2]}.")
        return value
    if NUMBER.fullmatch(text) and not (isinstance(before, str) and NUMBER.fullmatch(before)):
        return float(text) if "." in text else int(text)
    return text


def tally(book, sheet) -> str:
    """How often each choice of a drop-down column was made, and on which days. A day that was missed is easy to overlook
    in thirty rows and plain in "Leave 5 (...)"."""
    lines = []
    for areas, values in choices(book, sheet):
        found = {}
        for area in (area for ranges in areas for area in ranges.ranges):
            for number in range(area.min_row, min(area.max_row, sheet.max_row, MAX_ROWS) + 1):
                day = next((shown(cell.value) for cell in sheet[number] if isinstance(cell.value, datetime)), f"row {number}")
                for column in range(area.min_col, min(area.max_col, sheet.max_column) + 1):
                    if (value := sheet.cell(number, column).value) is not None and shown(value) in values:
                        found.setdefault(shown(value), []).append(day)
        if sum(map(len, found.values())) > 2:
            lines += [f"{value}: {len(days)}" + (f" ({', '.join(days)})" if len(days) <= 10 else "") for value, days in found.items()]
    return "\nHow many of each:\n" + "\n".join(lines) if lines else ""


def fill(data, order):
    from openpyxl.cell.cell import MergedCell
    from openpyxl.styles.numbers import is_date_format

    with ZipFile(BytesIO(data)) as package:
        names = package.namelist()
        if any(UNKEPT.search(name) for name in names) or any(
            SHAPES.search(package.read(name)) for name in names if re.fullmatch(r"xl/drawings/drawing\d+\.xml", name)
        ):
            raise Refused("That workbook has parts I would lose by saving it (macros, form controls, shapes or a signature).")
    book, cached = opened(data), opened(data, values=True)
    name = order.get("sheet") or next((s.title for s in book.worksheets if s.sheet_state == "visible"), book.sheetnames[0])
    if name not in book.sheetnames:
        raise Refused(f"There is no sheet called {str(name)[:60]!r}. It has: {', '.join(book.sheetnames)}.")
    sheet = book[name]
    lists, changed, rows, months = choices(book, sheet), 0, set(), set()
    for cell, value in targets(sheet, order.get("cells")):
        spot = cell.coordinate
        if isinstance(cell, MergedCell):
            raise Refused(f"{spot} is part of a merged cell; set its top left cell instead.")
        if isinstance(value, str) and SUM.fullmatch("=" + value.strip()):
            value = "=" + value.strip()  # as `row_text` shows it
        adds_up = isinstance(value, str) and SUM.fullmatch(value.replace(" ", ""))
        if isinstance(cell.value, str) and cell.value.startswith("=") and not (adds_up and SUM.fullmatch(cell.value.replace(" ", ""))):
            raise Refused(f"{spot} holds a formula, which works itself out. Leave it.")
        if value is not None and not isinstance(value, (str, int, float)):
            raise Refused(f"{spot} needs text, a number or a date.")
        if isinstance(value, str):
            value = value.strip()
            if len(value) > MAX_TEXT:
                raise Refused(f"{spot} takes at most {MAX_TEXT} characters.")
            if value.startswith("=") and not adds_up:
                raise Refused(f"{spot}: the only formula I can write is a plain total, like =SUM(H14:H44).")
            allowed = next((values for areas, values in lists if any(spot in area for area in areas)), None)
            if value and allowed is not None and value not in allowed:
                raise Refused(f"{spot} takes only: {', '.join(allowed)}.")
            if cell.number_format != "@":
                value = typed(spot, value, cell.value)
        style = cell.number_format
        if cell.value != (value if value != "" else None):
            changed += 1
        cell.value = None if value == "" else value
        if isinstance(value, datetime):
            months.add((value.year, value.month))  # setting a date gives the cell a format of its own; the form's is kept
            cell.number_format = style if is_date_format(style) else "d mmm yyyy"
        rows.add(cell.row)
    book.calculation.fullCalcOnLoad = True  # its totals are worked out again by whatever opens it
    out = BytesIO()
    book.save(out)
    # What is reported is read back from the saved file, never taken from what was asked for.
    kept = opened(out.getvalue())
    saved = kept[name]
    totals = {
        cell.row for line in saved.iter_rows(max_row=min(saved.max_row, MAX_ROWS)) for cell in line
        if isinstance(cell.value, str) and SUM.fullmatch(cell.value.replace(" ", ""))
    }
    # A date from another month than the ones just filled in is usually last time's.
    dated = [
        cell for line in saved.iter_rows(max_row=min(saved.max_row, MAX_ROWS)) for cell in line
        if months and isinstance(cell.value, datetime) and (cell.value.year, cell.value.month) not in months
        and cell.row not in rows
    ]
    text = "\n".join(filter(None, (row_text(saved, None, number) for number in sorted(rows | totals))))
    if dated:
        old = sorted({cell.row for cell in dated})
        text += "\nNot changed, and dated in another month:\n" + "\n".join(row_text(saved, None, number) for number in old)
    text += tally(kept, saved)
    short = [cell.coordinate for number in totals for cell in saved[number] if isinstance(cell.value, str) and left_out(saved, cell.value)]
    return {"sheet": name, "changed": changed, "rows": text, "old": [cell.coordinate for cell in dated], "short": short}, out.getvalue()


def main() -> int:
    limit()
    try:
        if sys.argv[1] == "read":
            wanted = max(1, int(sys.argv[2]))
            text = read(sys.stdin.buffer.read(), wanted)
            if not text:
                return 3
            sys.stdout.buffer.write(text[:wanted].encode("utf-8", errors="replace"))
            return 0
        order = json.loads(sys.stdin.buffer.readline())
        report, data = fill(sys.stdin.buffer.read(), order)
        sys.stdout.buffer.write(json.dumps(report).encode() + b"\n" + data)
        return 0
    except Refused as why:
        sys.stdout.buffer.write(str(why).encode("utf-8", errors="replace"))
        return 6
    except Exception:  # MemoryError too
        return 5


if __name__ == "__main__":
    sys.exit(main())
