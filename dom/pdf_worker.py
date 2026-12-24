"""Read, fill in or join PDFs in a process of its own, with memory and CPU limits (dom/workspace.py starts it).

A PDF is untrusted input from a chat, and a malformed one can take unbounded time or memory in a parser. This script
runs as a separate, killable process: the parent sends the file on stdin, a wall-clock timeout kills it, and the limits
below stop a runaway earlier. It imports nothing from Dom, only the PDF library.

Usage: python pdf_worker.py read <characters wanted>. Prints the form fields, if any, and the text (at most that many
       characters, UTF-8).
       python pdf_worker.py fill: stdin is a line of JSON {"cells": {field: value}}, then the PDF; stdout a line of JSON
       {"changed", "rows"}, then the PDF.
       python pdf_worker.py combine: stdin is a line of JSON {"parts": [{"name", "size", "pages"}]}, then the PDFs one
       after another; stdout as for fill.
Exit 0: done; 3: no text; 4: password-protected; 5: could not be read; 6: refused, with the reason on stdout.
"""

import json
import re
import sys
from io import BytesIO

MEMORY_BYTES = 512 * 1024 * 1024
CPU_SECONDS = 20
MAX_PAGES = 300
MAX_FIELDS = 500  # listed
MAX_TEXT = 4_000  # characters in one field
MAX_OUT = 20_000_000  # a PDF this makes
FIELDS_HEAD = "## Form fields"
PAGES = re.compile(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*")


class Refused(Exception):
    pass


def limit() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ImportError, ValueError, OSError):
        pass  # not every platform enforces both; the parent's wall-clock kill still applies


def opened(data: bytes):
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        return None
    return reader


def widgets(pages):
    """(field name, the field's dictionary, the widget) for every box of the form on these pages."""
    for page in pages:
        for entry in page.get("/Annots") or ():
            widget = entry.get_object()
            if widget.get("/Subtype") != "/Widget":
                continue
            field = widget if "/T" in widget else widget["/Parent"].get_object() if "/Parent" in widget else widget
            names, node, deep = [], field, 0
            while node is not None and deep < 20:
                if "/T" in node:
                    names.append(str(node["/T"]))
                node, deep = node.get("/Parent"), deep + 1
                node = node.get_object() if node is not None else None
            if names:
                yield ".".join(reversed(names)), field, widget


def inherited(field, key):
    for _ in range(20):
        if key in field:
            return field[key]
        if "/Parent" not in field:
            break
        field = field["/Parent"].get_object()
    return None


def fields(reader) -> dict:
    """name -> {"kind", "value", "choices", "label", "field", "widgets"} for what can be filled in, in page order."""
    found = {}
    for name, field, widget in widgets(reader.pages):
        kind, flags = inherited(field, "/FT"), int(inherited(field, "/Ff") or 0)
        if kind not in ("/Tx", "/Ch", "/Btn") or (kind == "/Btn" and flags & 1 << 16):  # a push button holds nothing
            continue
        entry = found.get(name)
        if entry is None:
            entry = found[name] = {
                "kind": "text" if kind == "/Tx" else "choice" if kind == "/Ch" else "radio" if flags & 1 << 15 else "tick",
                "value": inherited(field, "/V"), "choices": [], "label": str(field.get("/TU") or ""), "field": field,
                "widgets": [], "open": kind == "/Ch" and bool(flags & 1 << 18), "max": inherited(field, "/MaxLen"),
            }
            if kind == "/Ch":
                options = inherited(field, "/Opt") or ()
                entry["choices"] = [str(option[0] if isinstance(option, list) else option) for option in options]
                entry["shown"] = [str(option[1] if isinstance(option, list) else option) for option in options]
        entry["widgets"].append(widget)
        if kind == "/Btn":
            normal = (widget.get("/AP") or {}).get("/N")
            for state in normal.get_object() if normal is not None else ():
                if state != "/Off" and str(state)[1:] not in entry["choices"]:
                    entry["choices"].append(str(state)[1:])
    return found


def field_line(name: str, entry: dict) -> str:
    value = entry["value"]
    if entry["kind"] == "tick":
        value = "true" if value not in (None, "/Off") else "false"
    elif entry["kind"] == "radio":
        value = "" if value in (None, "/Off") else str(value)[1:]
    else:
        value = ", ".join(map(str, value)) if isinstance(value, list) else str(value if value is not None else "")
    notes = f" [tick]" if entry["kind"] == "tick" else ""
    if entry["kind"] in ("radio", "choice") and entry["choices"]:
        notes = f" [one of: {', '.join(entry['choices'])}]"
    label = f" ({entry['label'][:80]})" if entry["label"] else ""
    return f"{name}{label}{notes}={value[:MAX_TEXT]}".replace("\n", "\\n")


def signed(reader) -> bool:
    if "/DocMDP" in (reader.trailer["/Root"].get("/Perms") or {}):
        return True
    return any(field.get("/FT") == "/Sig" and field.get("/V") for field in (reader.get_fields() or {}).values())


def whole(data: bytes, name: str):
    """A reader for a PDF that is to be written out again."""
    reader = opened(data)
    if reader is None:
        raise Refused(f"{name} is password-protected. Ask the owner for a copy without a password.")
    if signed(reader):
        raise Refused(f"{name} is signed, and a new copy would break the signature.")
    return reader


def saved(writer) -> bytes:
    out = BytesIO()
    writer.write(out)
    if out.tell() > MAX_OUT:
        raise Refused(f"The new PDF would be larger than {MAX_OUT // 1_000_000} MB.")
    return out.getvalue()


def read(data: bytes, wanted: int) -> int:
    try:
        reader = opened(data)
        if reader is None:
            return 4
        out, size = [], 0
        try:
            listed = list(fields(reader).items())[:MAX_FIELDS]
        except Exception:  # a broken form is still a document to read
            listed = []
        for page in reader.pages[:MAX_PAGES]:
            text = page.extract_text() or ""
            out.append(text)
            size += len(text) + 2
            if size > wanted:
                break
    except MemoryError:
        return 5
    except Exception:
        return 5
    text = "\n\n".join(out).strip()
    if listed:
        head = "\n".join([FIELDS_HEAD, *(field_line(name, entry) for name, entry in listed)])
        text = f"{head}\n\n## Text\n{text}" if text else head
    if not text:
        return 3
    sys.stdout.buffer.write(text[:wanted].encode("utf-8", errors="replace"))
    return 0


def answered(name: str, entry: dict, value):
    """What goes into the field for `value`: a state name for a button, else the text."""
    kind, choices = entry["kind"], entry["choices"]
    if kind == "tick":
        if isinstance(value, bool) or str(value).strip().lower() in ("true", "false"):
            on = str(value).strip().lower() == "true"
            return "/" + (choices[0] if choices else "Yes") if on else "/Off"
        raise Refused(f"{name} is a tick box: give true or false.")
    if isinstance(value, bool) or not isinstance(value, (str, int, float, type(None))):
        raise Refused(f"{name} needs text.")
    text = "" if value is None else str(value)
    if kind == "radio":
        if text and text not in choices:
            raise Refused(f"{name} takes only: {', '.join(choices)}.")
        return "/" + text if text else "/Off"
    if kind == "choice" and text:
        if text in entry["shown"]:
            return choices[entry["shown"].index(text)]
        if text not in choices and not entry["open"]:
            raise Refused(f"{name} takes only: {', '.join(entry['shown'])}.")
        return text
    limit_ = entry["max"]
    if len(text) > min(MAX_TEXT, int(limit_) if limit_ else MAX_TEXT):
        raise Refused(f"{name} takes at most {min(MAX_TEXT, int(limit_) if limit_ else MAX_TEXT)} characters.")
    return text


def fill(data: bytes, order: dict) -> tuple[dict, bytes]:
    from pypdf import PdfWriter
    from pypdf.generic import NameObject

    cells = order.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise Refused('cells must say which field gets what, like {"full_name": "Alex Tan", "agree": true}.')
    writer = PdfWriter(clone_from=whole(data, "That PDF"))
    form = fields(writer)
    if not form:
        raise Refused("That PDF has no form fields, so there is nothing to fill in. Make a new document instead "
                      "(write a .docx).")
    wanted = {}
    for name, value in cells.items():
        if name not in form:
            raise Refused(f"There is no field {str(name)[:60]!r}. The fields are: {', '.join(list(form)[:40])}.")
        if any(other != name and str(entry["field"].get("/T")) == name for other, entry in form.items()):
            raise Refused(f"{name} is also part of another field's name, so I can't fill it alone.")
        wanted[name] = answered(name, form[name], value)
    changed = sum(field_line(name, form[name]) != field_line(name, {**form[name], "value": value})
                  for name, value in wanted.items())
    text = {name: value for name, value in wanted.items() if form[name]["kind"] in ("text", "choice")}
    if text:
        writer.update_page_form_field_values(list(writer.pages), text, auto_regenerate=False)
    for name, value in wanted.items():
        if name in text:
            continue
        form[name]["field"][NameObject("/V")] = NameObject(value)
        for widget in form[name]["widgets"]:
            normal = (widget.get("/AP") or {}).get("/N")
            has = normal is not None and value in normal.get_object()
            widget[NameObject("/AS")] = NameObject(value if has else "/Off")
    root = writer.root_object
    acro = root["/AcroForm"].get_object()
    acro.pop(NameObject("/XFA"), None)  # or Adobe shows its own empty copy of the form over what was filled in
    root.pop(NameObject("/Perms"), None)  # rights Adobe signed the blank form with, which a filled copy would fail
    writer.set_need_appearances_writer(True)  # a viewer may draw the letters the built-in font lacks
    out = saved(writer)
    kept = fields(opened(out))  # what is reported is read back from the saved file
    empty = [name for name, entry in kept.items() if entry["kind"] != "tick" and entry["value"] in (None, "", "/Off")]
    rows = [field_line(name, kept[name]) for name in wanted if name in kept]
    if empty:
        rows.append(f"Still empty: {', '.join(empty[:30])}" + (" and more" if len(empty) > 30 else ""))
    # The letters a form's own font lacks are saved, but a viewer that doesn't draw the field anew leaves them out.
    unseen = [name for name in text if any(ord(letter) > 255 for letter in str(text[name]))]
    return {"changed": changed, "rows": "\n".join(rows), "unseen": len(unseen)}, out


def chosen(spec: str, count: int, name: str) -> list[int]:
    """The page indexes `spec` names, in the order it names them; all of them for no spec."""
    if not spec:
        return list(range(count))
    if not PAGES.fullmatch(spec):
        raise Refused(f"{name}: pages are written like 1-3,5.")
    found = []
    for piece in spec.split(","):
        first, _, last = piece.partition("-")
        first, last = int(first), int(last or first)
        if not 1 <= first <= last <= count:
            raise Refused(f"{name} has {count} page{'s' if count != 1 else ''}: {piece} is not among them.")
        found += range(first - 1, last)
        if len(found) > MAX_PAGES:
            raise Refused(f"A new PDF holds at most {MAX_PAGES} pages.")
    return found


def combine(order: dict) -> tuple[dict, bytes]:
    from pypdf import PdfWriter

    writer, total = PdfWriter(), 0
    for part in order["parts"]:
        reader = whole(sys.stdin.buffer.read(part["size"]), part["name"])
        pages = chosen(part["pages"], len(reader.pages), part["name"])
        total += len(pages)
        if total > MAX_PAGES:
            raise Refused(f"A new PDF holds at most {MAX_PAGES} pages.")
        writer.append(reader, pages=pages, import_outline=False)
    out = saved(writer)
    return {"changed": 0, "rows": f"{len(opened(out).pages)} pages"}, out


def main() -> int:
    limit()
    if sys.argv[1] == "read":
        return read(sys.stdin.buffer.read(), max(1, int(sys.argv[2])))
    try:
        order = json.loads(sys.stdin.buffer.readline())
        report, data = combine(order) if sys.argv[1] == "combine" else fill(sys.stdin.buffer.read(), order)
        sys.stdout.buffer.write(json.dumps(report).encode() + b"\n" + data)
        return 0
    except Refused as why:
        sys.stdout.buffer.write(str(why).encode("utf-8", errors="replace"))
        return 6
    except Exception:  # MemoryError too
        return 5


if __name__ == "__main__":
    sys.exit(main())
