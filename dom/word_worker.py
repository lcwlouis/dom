"""Read Word and PowerPoint files, fill in a Word document or write a new one, in a process of its own, with memory and
CPU limits (dom/workspace.py starts it).

A document is untrusted input from a chat, like a PDF (dom/pdf_worker.py): the parent sends it on stdin, a wall-clock
timeout kills this process, and the limits below stop a runaway earlier. It imports nothing from Dom.

Usage: python word_worker.py read <characters wanted> docx|pptx: stdin is the file, stdout its text.
       python word_worker.py fill: stdin is a line of JSON {"cells": {"P3": text, "T1.B2": text}}, then the document;
       stdout a line of JSON {"changed", "rows"}, then the document.
       python word_worker.py make: stdin is Markdown; stdout as for fill.
       python word_worker.py probe: exit 0 when every library a reader needs can be loaded.
Exit 0: done; 3: nothing in it; 5: could not be read; 6: refused, with the reason on stdout.

A Word file is read like a sheet: each paragraph is P1, P2, ... and each table cell T1.B2, and filling names the same.
"""

import json
import posixpath
import re
import sys
from copy import deepcopy
from difflib import SequenceMatcher
from io import BytesIO
from zipfile import ZipFile

MEMORY_BYTES = 512 * 1024 * 1024
CPU_SECONDS = 20
MAX_UNPACKED = 80_000_000  # bytes a document may unpack to
MAX_PARTS = 3_000  # files inside one
MAX_CELLS = 2_000  # places one fill may set
MAX_TEXT = 4_000  # characters in one place
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")  # not allowed in XML

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
# Inside these, text is not what the paragraph shows: deleted or moved away, a text box of its own, or a second copy
# kept for old programs.
UNSEEN = {W + "del", W + "moveFrom", W + "txbxContent",
          "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"}
TEXT_TAGS = (W + "t", W + "tab", W + "br", W + "cr", W + "noBreakHyphen")
# A content control of one of these kinds holds more than its words, so new words would not be what it says.
BOUND = {"dataBinding", "dropDownList", "comboBox", "date", "checkbox", "picture", "docPartObj"}


class Refused(Exception):
    pass


def limit() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ImportError, ValueError, OSError):
        pass  # not every platform enforces both; the parent's wall-clock kill still applies


def checked(data: bytes) -> ZipFile:
    """The file's package, once it is small enough to open and holds no XML that could expand into more."""
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise Refused("That file is password-protected, or an old kind of Office file. Ask the owner for a copy without "
                      "a password, saved as .docx or .pptx.")
    package = ZipFile(BytesIO(data))
    parts = package.infolist()
    if len(parts) > MAX_PARTS or sum(part.file_size for part in parts) > MAX_UNPACKED:
        raise Refused("That file is too large to open.")
    for part in parts:
        if part.filename.lower().endswith((".xml", ".rels", ".vml")):
            # Office never writes a document type, and entities are declared in one. NULs out, so UTF-16 reads too.
            text = package.read(part).replace(b"\0", b"")
            if b"<!DOCTYPE" in text or b"<!ENTITY" in text:
                raise Refused("That file holds XML that Office never writes, so I won't open it.")
    return package


def clean(text: object) -> str:
    return CONTROL.sub("", str(text).replace("\r\n", "\n").replace("\r", "\n"))


# ---- reading a Word document -----------------------------------------------------------------------------------------


def blocks(element):
    """The paragraphs and tables directly in `element`, in order, through the wrappers Word puts around them."""
    for child in element:
        if child.tag in (W + "p", W + "tbl"):
            yield child
        elif child.tag in (W + "sdt", W + "sdtContent", W + "customXml", W + "ins", W + "moveTo"):
            yield from blocks(child)


def inner(element, tag):
    """`element`'s own rows or cells, through the same wrappers."""
    for child in element:
        if child.tag == tag:
            yield child
        elif child.tag in (W + "sdt", W + "sdtContent", W + "customXml", W + "ins", W + "moveTo"):
            yield from inner(child, tag)


def seen(node, top) -> bool:
    while (node := node.getparent()) is not None and node is not top:
        if node.tag in UNSEEN:
            return False
    return True


def pieces(top):
    """The text elements a paragraph shows, in order. A page or column break is layout, not text."""
    for node in top.iter(*TEXT_TAGS):
        if node.getparent().tag == W + "r" and not (node.tag == W + "br" and node.get(W + "type")) and seen(node, top):
            yield node


def said(node) -> str:
    if node.tag == W + "t":
        return node.text or ""
    return {W + "tab": "\t", W + "noBreakHyphen": "-"}.get(node.tag, "\n")


def text_of(paragraph) -> str:
    return "".join(said(node) for node in pieces(paragraph))


def places(body) -> list:
    """(address, element, its paragraphs) for every paragraph and table cell, in the order a reader meets them."""
    from openpyxl.utils import get_column_letter

    found, count = [], {"p": 0, "t": 0}

    def table(element):
        count["t"] += 1
        number = count["t"]
        for row_number, row in enumerate(inner(element, W + "tr"), start=1):
            before = row.find(f"{W}trPr/{W}gridBefore")
            column = 1 + (int(before.get(W + "val", 0)) if before is not None else 0)
            for cell in inner(row, W + "tc"):
                span = cell.find(f"{W}tcPr/{W}gridSpan")
                merged = cell.find(f"{W}tcPr/{W}vMerge")
                nested = [block for block in blocks(cell) if block.tag == W + "tbl"]
                if merged is None or merged.get(W + "val") == "restart":  # else it belongs to the cell above
                    paragraphs = [block for block in blocks(cell) if block.tag == W + "p"]
                    found.append((f"T{number}.{get_column_letter(column)}{row_number}", cell, paragraphs))
                column += int(span.get(W + "val", 1)) if span is not None else 1
                for each in nested:
                    table(each)

    for block in blocks(body):
        if block.tag == W + "tbl":
            table(block)
        else:
            count["p"] += 1
            found.append((f"P{count['p']}", block, [block]))
    return found


def line(address, paragraphs, styles) -> str:
    text = "\n".join(text_of(paragraph) for paragraph in paragraphs).replace("\n", "\\n")
    mark = ""
    if address.startswith("P"):
        style = paragraphs[0].find(f"{W}pPr/{W}pStyle")
        name = styles.get(style.get(W + "val"), "") if style is not None else ""
        if name.lower().startswith("heading") or name == "Title":
            mark = f" ({name.lower()})"
    return f"{address}{mark}={text}"


def opened(data: bytes):
    from docx import Document

    checked(data).close()
    return Document(BytesIO(data))


def read_docx(data: bytes, wanted: int) -> str:
    document = opened(data)
    styles = {style.style_id: style.name for style in document.styles}
    body = document.element.body
    out, size = [], 0
    for address, element, paragraphs in places(body):
        if address.startswith("P") and not text_of(element).strip():
            continue
        out.append(line(address, paragraphs, styles))
        size += len(out[-1]) + 1
        if size > wanted:
            break
    for name in ("header", "footer"):
        for section in document.sections:
            part = getattr(section, name)
            if not part.is_linked_to_previous:
                out += [f"{name}: {text}" for p in part._element.iter(W + "p") if (text := text_of(p).strip())]
    for box in body.iter(W + "txbxContent"):
        out += [f"text box: {text}" for p in box.iter(W + "p") if (text := text_of(p).strip())]
    return "\n".join(dict.fromkeys(out))  # an old program's second copy of a text box reads the same


# ---- filling one in --------------------------------------------------------------------------------------------------


def controls(element) -> list:
    """The content controls around `element`, nearest first."""
    found = []
    while (element := element.getparent()) is not None:
        if element.tag == W + "sdt":
            found.append(element)
    return found


def kinds(control) -> set:
    settings = control.find(W + "sdtPr")
    names = set() if settings is None else {node.tag.rpartition("}")[2] for node in settings}
    lock = None if settings is None else settings.find(W + "lock")
    if lock is not None and lock.get(W + "val") in ("contentLocked", "sdtContentLocked"):
        names.add("locked")
    return names & (BOUND | {"locked"})


def filled_in(control) -> None:
    """Word greys a control's words and replaces them on a click while it thinks they are still its own prompt."""
    for node in control.findall(f"{W}sdtPr/{W}showingPlcHdr"):
        node.getparent().remove(node)
    for style in control.iter(W + "rStyle"):
        if style.get(W + "val") == "PlaceholderText":
            style.getparent().remove(style)


def written(run, text: str, at: int) -> int:
    from docx.oxml.ns import qn
    from docx.oxml.parser import OxmlElement

    for index, chunk in enumerate(text.split("\t")):
        if index:
            run.insert(at, OxmlElement("w:tab"))
            at += 1
        if chunk:
            node = OxmlElement("w:t")
            node.text = chunk
            node.set(qn("xml:space"), "preserve")
            run.insert(at, node)
            at += 1
    return at


def shared_out(old: list, text: str) -> list:
    """`text` cut into one piece for each of `old`. A word that was there stays in its piece, and new words go where the
    ones they replace were, or else after the word before them."""
    words, new = re.findall(r"\w+|\W", "".join(old)), re.findall(r"\w+|\W", text)
    owner = [index for index, piece in enumerate(old) for _ in piece]
    starts, at = [], 0
    for word in words:
        starts.append(at)
        at += len(word)
    out = [""] * len(old)
    if not owner:
        if out:
            out[0] = text
        return out
    for kind, first, last, low, high in SequenceMatcher(None, words, new, autojunk=False).get_opcodes():
        if kind == "equal":
            for at in range(starts[first], starts[last - 1] + len(words[last - 1])):
                out[owner[at]] += "".join(old)[at]
        elif high > low:
            out[owner[starts[first] if last > first else max(0, starts[first - 1] if first else 0)]] += "".join(new[low:high])
    return out


def set_text(paragraph, text: str, where: str) -> None:
    """Give a paragraph these words. Only the part that differs is written, looking like what it replaces, so a bold
    "Name:" stays bold and the name after it plain. What is in it besides words (a picture, a footnote mark) stays too."""
    from docx.oxml.parser import OxmlElement

    if text == text_of(paragraph):
        return
    if next(paragraph.iter(W + "fldChar", W + "fldSimple", W + "instrText"), None) is not None:
        raise Refused(f"{where} holds a field (a date or a number Word works out itself), which new words would break. "
                      "Leave it.")
    within = [node for node in paragraph.iter(W + "sdt") if seen(node, paragraph)]
    around = controls(paragraph)
    if any(kinds(control) for control in [*within, *around]):
        raise Refused(f"{where} is a list, date, tick box or locked box of Word's own, which I can't set. "
                      "Tell the owner to choose it in Word.")
    scope = paragraph
    if within:
        if len(within) != 1:
            raise Refused(f"{where} has several boxes to fill in, which I can't tell apart. Tell the owner.")
        scope = within[0]
        before, after, inside = "", "", False
        for node in pieces(paragraph):
            if scope in node.iterancestors():
                inside = True
            elif inside:
                after += said(node)
            else:
                before += said(node)
        if len(text) < len(before) + len(after) or not (text.startswith(before) and text.endswith(after)):
            raise Refused(f"{where} is {before!r}, then a box, then {after!r}: keep the words around the box as they are.")
        text = text[len(before):len(text) - len(after)]
        filled_in(scope)
        scope = scope.find(W + "sdtContent")
    for control in around:
        filled_in(control)
    nodes = list(pieces(scope))
    if not nodes:
        run = OxmlElement("w:r")
        look = paragraph.find(f"{W}pPr/{W}rPr")
        if look is not None:
            run.append(deepcopy(look))
        scope.append(run)
        written(run, text, len(run))
        return
    emptied = []
    for node, words in zip(nodes, shared_out([said(node) for node in nodes], text)):
        if words != said(node):
            run = node.getparent()
            at = run.index(node)
            run.remove(node)
            written(run, words, at)
            emptied += [run] if run not in emptied else []
    for other in emptied if text else emptied[1:]:  # an emptied place keeps one run, for how its words looked
        if all(child.tag == W + "rPr" for child in other):
            parent = other.getparent()
            parent.remove(other)
            if parent.tag == W + "hyperlink" and not len(parent):
                parent.getparent().remove(parent)


def put(paragraphs, text: str, where: str) -> list:
    """Set a place to `text`, a newline starting another paragraph like the last. Returns the paragraphs it now is."""
    from docx.oxml.parser import OxmlElement

    if "\n".join(text_of(p) for p in paragraphs) == text:
        return []
    if not paragraphs:
        raise Refused(f"{where} has nowhere to write.")
    lines = text.split("\n")
    last, taken = paragraphs[-1], list(paragraphs)
    model = next(reversed(list(pieces(last))), None)
    look = model.getparent().find(W + "rPr") if model is not None else last.find(f"{W}pPr/{W}rPr")
    look = None if look is None else deepcopy(look)
    for _ in lines[len(taken):]:
        extra = OxmlElement("w:p")
        settings = last.find(W + "pPr")
        if settings is not None:
            settings = deepcopy(settings)
            for node in settings.findall(W + "sectPr"):
                settings.remove(node)
            extra.append(settings)
        if look is not None:
            run = OxmlElement("w:r")
            run.append(deepcopy(look))
            extra.append(run)
        taken[-1].addnext(extra)
        taken.append(extra)
    # A section ends with the paragraph that says so: it is the last of the new ones that must.
    if taken[-1] is not last and (ending := last.find(f"{W}pPr/{W}sectPr")) is not None:
        settings = taken[-1].find(W + "pPr")
        if settings is None:
            settings = OxmlElement("w:pPr")
            taken[-1].insert(0, settings)
        settings.append(ending)
    for index, paragraph in enumerate(taken):
        value = lines[index] if index < len(lines) else ""
        if index >= len(paragraphs):
            run = paragraph.find(W + "r")
            if run is None:
                run = OxmlElement("w:r")
                paragraph.append(run)
            written(run, value, len(run))
        else:
            set_text(paragraph, value, where)
    return taken


def fill(data: bytes, order: dict) -> tuple[dict, bytes]:
    cells = order.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise Refused('cells must say what goes where, like {"P3": "Dear Ms Tan", "T1.B2": "Alex"}.')
    if len(cells) > MAX_CELLS:
        raise Refused(f"Set at most {MAX_CELLS} places at a time.")
    with checked(data) as package:
        names = [name.lower() for name in package.namelist()]
    if any("vbaproject" in name for name in names):
        raise Refused("That document has macros, and I never change a file with macros.")
    if any("_xmlsignatures/" in name for name in names):
        raise Refused("That document is signed, and changing it would break the signature.")
    document = opened(data)
    body = document.element.body
    if next(body.iter(W + "ins", W + "del", W + "moveFrom", W + "moveTo"), None) is not None:
        raise Refused("That document has tracked changes waiting. Ask the owner to accept or reject them in Word first.")
    found = {address: (element, paragraphs) for address, element, paragraphs in places(body)}
    orders = {}
    for where, value in cells.items():
        address = str(where).strip().upper()
        if address not in found:
            raise Refused(f"There is no {str(where)[:40]!r}. Addresses look like P3 or T1.B2, as a read shows them.")
        if value is not None and not isinstance(value, (str, int, float)):
            raise Refused(f"{address} needs text.")
        text = clean("" if value is None else value)
        if len(text) > MAX_TEXT:
            raise Refused(f"{address} takes at most {MAX_TEXT} characters.")
        orders[address] = text
    changed, touched = 0, []
    for address, text in orders.items():
        element, paragraphs = found[address]
        now = put(paragraphs, text, address)
        changed += bool(now)
        touched += [element, *now]
    wanted = [address for address, element, paragraphs in places(body)
              if element in touched or any(p in touched for p in paragraphs)]
    out = BytesIO()
    document.save(out)
    return {"changed": changed, "rows": lines_at(out.getvalue(), wanted)}, out.getvalue()


def lines_at(data: bytes, wanted: list) -> str:
    """What the saved file says at these addresses."""
    document = opened(data)
    styles = {style.style_id: style.name for style in document.styles}
    wanted = set(wanted)
    return "\n".join(line(address, paragraphs, styles)
                     for address, _, paragraphs in places(document.element.body) if address in wanted)


# ---- a new document from Markdown ------------------------------------------------------------------------------------


def write_inline(paragraph, token, *, bold=False) -> None:
    strong, emphasis, link, shown = int(bold), 0, "", ""
    for child in token.children or ():
        kind, text = child.type, ""
        if kind in ("strong_open", "strong_close"):
            strong += 1 if kind == "strong_open" else -1
        elif kind in ("em_open", "em_close"):
            emphasis += 1 if kind == "em_open" else -1
        elif kind == "link_open":
            link, shown = str(child.attrGet("href") or ""), ""
        elif kind == "link_close":
            text = f" ({link})" if link and link.removeprefix("mailto:") != shown else ""
            link = ""
        elif kind in ("softbreak", "hardbreak"):  # a sign-off is written on lines of its own, and means them
            paragraph.add_run().add_break()
        elif kind == "image":
            text = f"{child.content} ({child.attrGet('src')})"
        else:
            text = child.content
        if link:
            shown += text
        if text:
            run = paragraph.add_run(clean(text))
            run.bold, run.italic = strong > 0 or None, emphasis > 0 or None
            if kind == "code_inline":
                run.font.name = "Courier New"


def numbering(document, style: str, start: int):
    """A numbering of its own for one numbered list, so that it does not carry on from the list before it."""
    from docx.oxml.parser import OxmlElement
    from docx.oxml.ns import qn

    number = document.styles[style].element.find(f"{W}pPr/{W}numPr/{W}numId")
    if number is None:
        return None
    root = document.part.numbering_part.element
    shared = root.num_having_numId(int(number.get(qn("w:val"))))
    own = root.add_num(shared.abstractNumId.val)
    again = OxmlElement("w:startOverride")
    again.set(qn("w:val"), str(start))
    own.add_lvlOverride(ilvl=0).append(again)
    return own.numId


def make(text: str) -> tuple[dict, bytes]:
    from docx import Document
    from docx.shared import Mm, Pt
    from markdown_it import MarkdownIt

    if not text.strip():
        raise Refused('Write needs the document in "content", as Markdown.')
    document = Document()
    document.styles["Normal"].font.name = "Calibri"  # the library's own template mixes two fonts, on US paper
    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(25)
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(clean(text))
    lists, quoted, style, number, fresh, row, rows, tabled = [], 0, None, None, False, None, [], False
    for token in tokens:
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            name = "List Number" if kind == "ordered_list_open" else "List Bullet"
            name += f" {min(len(lists) + 1, 3)}" if lists else ""
            own = numbering(document, name, int(token.attrGet("start") or 1)) if kind == "ordered_list_open" else None
            lists.append((name, own))
        elif kind in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif kind == "list_item_open":
            fresh = True
        elif kind in ("blockquote_open", "blockquote_close"):
            quoted += 1 if kind == "blockquote_open" else -1
        elif kind == "heading_open":
            style = f"Heading {token.tag[1]}"
        elif kind == "heading_close":
            style = None
        elif kind == "tr_open":
            row = []
        elif kind == "tr_close":
            rows.append(row)
            row = None
        elif kind == "table_close":
            table = document.add_table(rows=len(rows), cols=max(map(len, rows)), style="Table Grid")
            for index, (cells, given) in enumerate(zip(table.rows, rows)):
                for cell, content in zip(cells.cells, given):
                    write_inline(cell.paragraphs[0], content, bold=index == 0)
            rows, tabled = [], True
        elif kind == "inline":
            if row is not None:
                row.append(token)
                continue
            number = None
            if style:
                paragraph = document.add_paragraph(style=style)
            elif lists and fresh:
                name, number = lists[-1]
                paragraph, fresh = document.add_paragraph(style=name), False
            elif lists:
                paragraph = document.add_paragraph(style="List Continue")
            else:
                paragraph = document.add_paragraph(style="Quote" if quoted else None)
            if number is not None:
                settings = paragraph._p.get_or_add_pPr().get_or_add_numPr()
                settings.get_or_add_ilvl().val = 0
                settings.get_or_add_numId().val = number
            if tabled and not style:  # a table leaves no space below it; a heading brings its own
                paragraph.paragraph_format.space_before = Pt(10)
            tabled = False
            write_inline(paragraph, token)
        elif kind in ("fence", "code_block"):
            for each in token.content.rstrip("\n").split("\n"):
                document.add_paragraph(style="No Spacing").add_run(each).font.name = "Courier New"
    out = BytesIO()
    document.save(out)
    saved = read_docx(out.getvalue(), 4 * len(text) + 1_000)
    return {"changed": 0, "rows": saved}, out.getvalue()


# ---- reading a presentation ------------------------------------------------------------------------------------------


def read_pptx(data: bytes, wanted: int) -> str:
    """One block a slide: its text, its tables and the speaker's notes. Only parts inside the file are followed."""
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)
    package = checked(data)
    names = set(package.namelist())

    def xml(name):
        return etree.fromstring(package.read(name), parser)

    def related(name):
        folder, base = posixpath.split(name)
        rels = posixpath.join(folder, "_rels", base + ".rels")
        found = {}
        for node in xml(rels) if rels in names else ():
            if node.get("TargetMode") != "External":
                target = node.get("Target", "")
                path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
                found[node.get("Id")] = (node.get("Type", ""), path)
        return found

    def paragraphs(element):
        for paragraph in element.iter(A + "p"):
            text = "".join((node.text or "") if node.tag == A + "t" else " " for node in paragraph.iter(A + "t", A + "br"))
            if text.strip():
                yield text

    main = "ppt/presentation.xml"
    links, out, size = related(main), [], 0
    for number, entry in enumerate(xml(main).iter(P + "sldId"), start=1):
        name = links.get(entry.get(R + "id"), ("", ""))[1]
        if name not in names:
            continue
        slide = xml(name)
        lines = [f"## Slide {number}" + (" (hidden)" if slide.get("show") == "0" else "")]
        for shape in slide.iter(P + "sp", P + "graphicFrame"):
            tables = list(shape.iter(A + "tbl"))
            for table in tables:
                lines += [" | ".join(" ".join(paragraphs(cell)) for cell in row.iter(A + "tc"))
                          for row in table.iter(A + "tr")]
            if not tables:
                lines += paragraphs(shape)
        for kind, notes in related(name).values():
            if kind.endswith("/notesSlide") and notes in names:
                for shape in xml(notes).iter(P + "sp"):
                    holder = shape.find(f"{P}nvSpPr/{P}nvPr/{P}ph")
                    if holder is not None and holder.get("type") == "body":
                        lines += [f"notes: {text}" for text in paragraphs(shape)]
        out.append("\n".join(lines))
        size += len(out[-1]) + 2
        if size > wanted:
            break
    return "\n\n".join(out)


def main() -> int:
    limit()
    try:
        mode = sys.argv[1]
        if mode == "probe":
            import docx  # noqa: F401
            import lxml.etree  # noqa: F401
            import markdown_it  # noqa: F401
            import openpyxl  # noqa: F401
            import pypdf  # noqa: F401
            return 0
        if mode == "read":
            wanted = max(1, int(sys.argv[2]))
            reader = read_pptx if sys.argv[3] == "pptx" else read_docx
            text = reader(sys.stdin.buffer.read(), wanted)
            if not text:
                return 3
            sys.stdout.buffer.write(text[:wanted].encode("utf-8", errors="replace"))
            return 0
        if mode == "make":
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
