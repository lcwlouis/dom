"""Read or fill an Excel workbook in a process of its own, with memory and CPU limits (dom/workspace.py starts it).

A workbook is untrusted input from a chat, like a PDF (dom/pdf_worker.py): the parent sends it on stdin, a wall-clock
timeout kills this process, and the limits below stop a runaway earlier. It imports nothing from Dom.

Usage: python sheet_worker.py read <characters wanted>: stdin is the workbook, stdout its text.
       python sheet_worker.py make: stdin is CSV, a line "## Name" starting a sheet; stdout as for fill.
       python sheet_worker.py fill: stdin and stdout are each a line of JSON, then a workbook. The JSON in is
       {"cells": {"D9": value, "C14:J14": [values]}, "sheet": name or null}; out,
       {"sheet", "changed", "rows", "old", "short"}: the last two name cells still to look at.
Exit 0: done; 3: nothing in it; 5: could not be read; 6: refused, with the reason on stdout.
"""

import csv
import json
import re
import sys
from datetime import date, datetime, time
from io import BytesIO, StringIO
from zipfile import ZipFile

MEMORY_BYTES = 512 * 1024 * 1024
CPU_SECONDS = 20
MAX_UNPACKED = 60_000_000  # bytes a workbook may unpack to
MAX_ROWS = 5_000  # rows shown of a sheet
MAX_CELLS = 2_000  # cells one fill may set
MAX_TEXT = 2_000  # characters in one cell
MAX_MADE = 50_000  # cells in a new workbook
MAX_PARTS = 3_000  # files inside a workbook
# Parts openpyxl would drop on saving: a form that has them is refused, never handed back without them.
UNKEPT = re.compile(r"vbaProject|/ctrlProps/|/activeX/|/embeddings/|_xmlsignatures/|/diagrams/|/slicers/|/threadedComments/", re.I)
SHAPES = re.compile(rb"<(?:xdr:)?(?:sp|grpSp|cxnSp)[ >]")
REF = re.compile(r"\$?([A-Z]{1,3})\$?([1-9]\d{0,6})(?::\$?([A-Z]{1,3})\$?([1-9]\d{0,6}))?")
DAY = re.compile(r"(\d{4}-\d\d-\d\d)(?: ([A-Za-z]{3})[a-z]*)?")  # a date as it is read out, weekday and all
NUMBER = re.compile(r"-?(?:0|[1-9]\d{0,14})(?:\.\d{1,10})?")  # not 0830 or a long card number: those are text
SUM = re.compile(r"=SUM\((\$?[A-Z]{1,3}\$?\d{1,7}:\$?[A-Z]{1,3}\$?\d{1,7})\)", re.I)


AMOUNT = re.compile(r"(?P<minus>-)?(?P<sign>[A-Z]{0,3}\$|[£€¥₹₩])? ?(?P<whole>\d{1,3}(?:,\d{3})+|0|[1-9]\d{0,14})"
                    r"(?P<part>\.\d{1,4})?(?P<percent>%)?")
# What a formula in a new workbook may hold: these functions, cells of its own sheets, numbers, text and arithmetic.
# Nothing that reaches outside the file (a link, a web call, another workbook, DDE) can be spelled with them.
FUNCTIONS = frozenset({"SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "COUNTIF", "SUMIF", "IF", "ROUND"})
TOKEN = re.compile(r"""\s+
    | (?P<call>[A-Za-z][A-Za-z0-9_.]*)\s*\(
    | (?P<sheet>'(?:[^'\[\]]|'')+'!|[A-Za-z_][A-Za-z0-9_]*!)?
      (?P<ref>\$?[A-Za-z]{1,3}\$?\d{1,7}(?::\$?[A-Za-z]{1,3}\$?\d{1,7})?)(?![A-Za-z0-9_(!])
    | "(?:[^"]|"")*" | \d+(?:\.\d+)? | TRUE\b | FALSE\b | <> | <= | >= | [-+*/^&=<>%(),]""", re.X)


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
        parts = package.infolist()
        if len(parts) > MAX_PARTS or sum(item.file_size for item in parts) > MAX_UNPACKED:
            raise Refused("That workbook is too large to open.")
        for part in parts:
            if part.filename.lower().endswith((".xml", ".rels", ".vml")):
                # Office never writes a document type, and entities are declared in one. NULs out, so UTF-16 reads too.
                text = package.read(part).replace(b"\0", b"")
                if b"<!DOCTYPE" in text or b"<!ENTITY" in text:
                    raise Refused("That workbook holds XML that Office never writes, so I won't open it.")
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


def formula(spot, text, sheets) -> None:
    """Refuse a formula that holds anything but what `TOKEN` and `FUNCTIONS` allow."""
    at, depth = 1, 0
    while at < len(text):
        found = TOKEN.match(text, at)
        sheet = found and found["sheet"]
        if (not found or (found["call"] and found["call"].upper() not in FUNCTIONS)
                or (sheet and sheet[:-1].strip("'").replace("''", "'").casefold() not in sheets)):
            raise Refused(f"{spot}: a formula may use only {', '.join(sorted(FUNCTIONS))} and plain arithmetic on cells of "
                          "this workbook. Write the value itself instead.")
        if found["call"] or found.group().strip() in ("(", ")"):
            depth += -1 if found.group() == ")" else 1
            if depth < 0:
                break
        at = found.end()
    if depth or len(text) == 1:
        raise Refused(f"{spot}: that formula is cut short. In CSV, put a formula that has a comma in double quotes.")


def counted(text):
    """(number, how it is shown) for "$1,200.50", "S$80", "1,200" or "25%", or None. As text such a cell looks right and
    adds up to nothing."""
    match = AMOUNT.fullmatch(text)
    if match is None or not (match["sign"] or match["percent"] or "," in match["whole"]) or (match["sign"] and match["percent"]):
        return None
    part = match["part"] or ""
    value = float(match["whole"].replace(",", "") + part) if part or match["percent"] else int(match["whole"].replace(",", ""))
    if match["minus"]:
        value = -value
    shape = ("#,##0" if not match["percent"] else "0") + ("." + "0" * (len(part) - 1) if part else "")
    if match["percent"]:
        return round(value / 100, 6), shape + "%"
    return value, f'"{match["sign"]}"{shape}' if match["sign"] else shape


def add_up(sheet) -> None:
    """Make the numbers in a last row called a total real sums, where they are the sum of what is above. The home model
    works totals out and types them, and such a number stays as it was when the owner changes a cost."""
    end = sheet.max_row
    if not any(isinstance(cell.value, str) and "total" in cell.value.casefold() for cell in sheet[end]):
        return  # 2, 3 and 5 may just be three things
    for cell in sheet[end]:
        above = [sheet.cell(number, cell.column).value for number in range(2, end)]
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in (cell.value, *above)):
            continue
        if len(above) > 1 and abs(sum(above) - cell.value) < 0.005 and any(above):
            cell.value = f"=SUM({cell.column_letter}2:{cell.column_letter}{end - 1})"


def make(text):
    """A new workbook from CSV. The header row is bold and stays in view; dates and numbers are stored as such."""
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    tables, cells = [], 0
    for row in csv.reader(StringIO(ILLEGAL_CHARACTERS_RE.sub("", text), newline=""), skipinitialspace=True):
        if row and row[0].startswith("## "):
            name = ",".join(row)[3:].strip().rstrip(",").strip()
            if not name or len(name) > 31 or re.search(r"[\[\]:*?/\\]", name):
                raise Refused(f"{name[:40]!r} can't be a sheet's name: at most 31 characters, none of [ ] : * ? / \\.")
            tables.append((name, []))
        elif any(value.strip() for value in row):
            if not tables:
                tables.append(("Sheet1", []))
            tables[-1][1].append([value.strip() for value in row])
            cells += len(row)
    if not cells:
        raise Refused('Write needs the rows in "content", as CSV, the column names first.')
    if cells > MAX_MADE or any(len(rows) > MAX_ROWS for _, rows in tables):
        raise Refused(f"A new workbook holds at most {MAX_ROWS} rows a sheet and {MAX_MADE} cells.")
    names = {name.casefold() for name, _ in tables}
    if len(names) != len(tables):
        raise Refused("Two sheets have the same name.")
    book = Workbook()
    book.remove(book.active)
    for name, rows in tables:
        sheet, widths = book.create_sheet(name), {}
        for number, row in enumerate(rows, start=1):
            for column, value in enumerate(row, start=1):
                if not value:
                    continue
                cell = sheet.cell(number, column)
                spot = f"{name} {cell.coordinate}"
                if len(value) > MAX_TEXT:
                    raise Refused(f"{spot} takes at most {MAX_TEXT} characters.")
                if value.startswith("="):
                    formula(spot, value, names)
                    cell.value = value
                elif number == 1:
                    cell.value = value
                elif (amount := counted(value)) is not None:
                    cell.value, cell.number_format = amount
                else:
                    cell.value = typed(spot, value, None)
                    if isinstance(cell.value, datetime):
                        cell.number_format = "d mmm yyyy"
                if number == 1:
                    cell.font = Font(name="Calibri", size=11, bold=True)
                if not value.startswith("="):
                    widths[column] = max(widths.get(column, 0), len(value))
        add_up(sheet)
        for column, width in widths.items():
            sheet.column_dimensions[get_column_letter(column)].width = min(max(width + 3, 9), 60)
        sheet.freeze_panes = "A2"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)  # all columns on one page's width
        sheet.page_setup.fitToHeight = 0
        if sum(widths.values()) + 3 * len(widths) > 100:  # letters across an upright page
            sheet.page_setup.orientation = "landscape"
    book.calculation.fullCalcOnLoad = True
    out = BytesIO()
    book.save(out)
    return {"changed": 0, "rows": read(out.getvalue(), 4 * len(text) + 1_000)}, out.getvalue()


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
        if sys.argv[1] == "make":
            report, data = make(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        else:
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
