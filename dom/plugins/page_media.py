"""Files a plugin page hands to Dom (plugins-as-builds spec §7): checked by content, never by name, and rebuilt so
nothing but their content is kept. An image keeps only its pixels (no EXIF, GPS, ICC profile or text chunks), a PDF
only its pages (no document info, XMP, embedded files, forms, annotations or actions), and a CSV only its cells, with
any cell a spreadsheet would run as a formula made plain text."""

from __future__ import annotations

import csv
import io
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

MAX_SIDE = 4096
MAX_PIXELS = 40_000_000  # an image past this isn't decoded at all
MAX_RATIO = 20  # Telegram refuses photos longer than this to one side
PDF_PAGES = 50
PDF_SECONDS = 20  # a PDF is read in a child process, killed past this: a few KB can make pypdf work for hours
PDF_MEMORY = 1024 * 1024 * 1024  # the child's address space, where the system enforces it
CSV_ROWS = 20_000
EXTENSIONS = {"png": (".png",), "jpeg": (".jpg", ".jpeg"), "pdf": (".pdf",), "csv": (".csv",)}
IMAGES = {"png": "PNG", "jpeg": "JPEG"}  # what a page may post
UPLOAD_IMAGES = {**IMAGES, "webp": "WEBP"}  # what a viewer may upload
FORMATS = UPLOAD_IMAGES
UPLOAD_EXTENSIONS = {"png": ".png", "jpeg": ".jpg", "webp": ".webp", "pdf": ".pdf"}
_STEM = re.compile(r"[^A-Za-z0-9 _-]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FORMULA = re.compile(r"[=+@\t\r-]")  # a spreadsheet would run a cell that starts so
_NEGATIVE_NUMBER = re.compile(r"-(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


class Refused(ValueError):
    """A file Dom's own checks turned away; its message is for the viewer."""


@dataclass(frozen=True)
class Media:
    kind: str  # png, jpeg, pdf or csv
    filename: str
    data: bytes  # what is sent: the rebuilt file
    text: str  # all of a PDF's or CSV's text, for the private-text check (Jev reads its start); nothing for an image


def sniff(data: bytes) -> str | None:
    """The kind of `data` by its content: png, jpeg, pdf, csv (UTF-8 text with no control characters), or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"%PDF-"):
        return "pdf"
    try:
        text = data.decode("utf-8-sig").lstrip("\ufeff")
    except UnicodeDecodeError:
        return None
    return "csv" if text.strip() and not _CONTROL.search(text) else None


def clean_image(data: bytes, kind: str, *, scale: bool = False) -> bytes:
    """The image's pixels, upright, in a new file of the same format. Past MAX_SIDE a side, or more than MAX_RATIO
    times as long as wide, it is refused, or with `scale` shrunk to MAX_SIDE. ValueError for anything else."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != FORMATS[kind]:
                raise Refused("The image isn't what it looks like.")
            width, height = image.size  # read from the header, before any pixels are decoded
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                raise Refused("The image is too large.")
            if not scale and (width > MAX_SIDE or height > MAX_SIDE):
                raise Refused(f"Images can be at most {MAX_SIDE} px a side.")
            if not scale and max(width, height) > MAX_RATIO * min(width, height):
                raise Refused(f"Images can be at most {MAX_RATIO} times as long as they are wide.")
            image.load()
            alpha = kind != "jpeg" and (image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info)
            upright = ImageOps.exif_transpose(image)  # a phone photo's orientation, before its EXIF goes
            pixels = upright.convert("RGBA" if alpha else "RGB")
            if scale:
                pixels.thumbnail((MAX_SIDE, MAX_SIDE))
    except Refused:
        raise
    except Exception as error:  # Pillow raises many kinds for a broken file; none of their words reach the viewer
        raise ValueError("The image couldn't be read.") from error
    pixels.info = {}  # nothing of the original's metadata goes into the new file
    out = io.BytesIO()
    pixels.save(out, FORMATS[kind], **({"quality": 90} if kind != "png" else {}))
    return out.getvalue()


def clean_pdf(data: bytes, *, text: bool = True) -> tuple[bytes, str]:
    """A PDF rebuilt from its pages alone, and (with `text`) all its page text. Nothing else of the original goes
    along: no document info or XMP, no embedded files, no forms, annotations or links, no document or page actions
    (JavaScript, OpenAction, AA). It is read in a child process with no secrets in its environment, killed after
    PDF_SECONDS: pypdf's text extraction can be made to run for hours by a few KB, and would hold Dom's own process.
    ValueError for one that doesn't parse, is encrypted, has more than PDF_PAGES pages or takes too long."""
    root = str(Path(__file__).resolve().parents[2])
    code = f"import sys; sys.path.insert(0, {root!r}); from dom.plugins.page_media import _pdf_child; _pdf_child()"
    try:
        done = subprocess.run([sys.executable, "-I", "-c", code, "text" if text else "plain", str(PDF_SECONDS)],
                              input=data, capture_output=True, timeout=PDF_SECONDS, env={}, cwd="/")
    except subprocess.TimeoutExpired:
        raise ValueError("The PDF took too long to read.") from None
    out = done.stdout
    if done.returncode == 0 and out[:1] == b"K" and len(out) >= 9:
        size = int.from_bytes(out[1:9], "big")
        return out[9:9 + size], out[9 + size:].decode("utf-8", "replace")
    if done.returncode == 0 and out[:1] == b"R":
        raise ValueError(out[1:200].decode("utf-8", "replace"))
    raise ValueError("The PDF couldn't be read.")


def _pdf_child() -> None:
    """The child's side of clean_pdf: the PDF on stdin; K, its size and bytes, then its text, or R and why not."""
    import resource

    seconds = int(sys.argv[2])
    for limit, value in ((resource.RLIMIT_CPU, seconds), (resource.RLIMIT_AS, PDF_MEMORY)):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):  # macOS doesn't enforce an address-space limit; the timeout still holds
            pass
    try:
        clean, text = _rebuild_pdf(sys.stdin.buffer.read(), sys.argv[1] == "text")
    except Refused as error:
        sys.stdout.buffer.write(b"R" + str(error).encode())
        return
    sys.stdout.buffer.write(b"K" + len(clean).to_bytes(8, "big") + clean + text.encode("utf-8", "replace"))


def _rebuild_pdf(data: bytes, with_text: bool) -> tuple[bytes, str]:
    import logging

    from pypdf import PdfReader, PdfWriter

    logging.disable(logging.WARNING)  # pypdf's warnings about a broken file aren't wanted on the child's stderr
    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        raise Refused("Encrypted PDFs aren't taken.")
    if not 0 < len(reader.pages) <= PDF_PAGES:
        raise Refused(f"A PDF can have at most {PDF_PAGES} pages.")
    writer = PdfWriter()
    text = []
    for page in reader.pages:
        for key in ("/Annots", "/AA", "/Metadata", "/PieceInfo"):  # off the source page, so add_page copies none of it
            if key in page:
                del page[key]
        if with_text:
            text.append(page.extract_text() or "")
        writer.add_page(page)
    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), "\n".join(text)


def clean_csv(data: bytes) -> tuple[bytes, str]:
    """The CSV rewritten, with each cell a spreadsheet would run as a formula (=, +, -, @, tab, return) prefixed with
    an apostrophe, and all of its text."""
    text = data.decode("utf-8-sig").lstrip("\ufeff")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    try:
        for count, row in enumerate(csv.reader(io.StringIO(text)), 1):
            if count > CSV_ROWS:
                raise ValueError(f"A CSV can have at most {CSV_ROWS} rows.")
            cleaned = []
            for cell in row:
                visible = cell.lstrip("\ufeff")
                if _FORMULA.match(visible) and not _NEGATIVE_NUMBER.fullmatch(cell):
                    cell = "'" + cell
                cleaned.append(cell)
            writer.writerow(cleaned)
    except csv.Error as error:
        raise ValueError("The CSV couldn't be read.") from error
    return out.getvalue().encode("utf-8"), text


def filename(name: str, kind: str) -> str:
    """A plain file name for `kind`. A name whose extension says another kind is refused (a PNG named .pdf)."""
    stem, dot, extension = name.strip().rpartition(".")
    if not dot:
        stem, extension = extension, ""
    elif extension and "." + extension.lower() not in EXTENSIONS[kind]:
        raise ValueError(f"The file is a {kind.upper()}, not a .{extension}.")
    stem = " ".join(_STEM.sub("", stem).split())[:40] or "page"
    return stem + EXTENSIONS[kind][0]


def prepare_send(data: bytes, name: str) -> Media:
    """A page's file for its chat: PNG or JPEG (re-encoded), PDF or CSV (rebuilt). ValueError says why not."""
    kind = sniff(data)
    if kind is None:
        raise ValueError("Only PNG, JPEG, PDF or CSV files can be posted.")
    named = filename(name, kind)
    if kind in IMAGES:
        return Media(kind, named, clean_image(data, kind), "")
    clean, text = clean_pdf(data) if kind == "pdf" else clean_csv(data)
    return Media(kind, named, clean, text)


def prepare_upload(data: bytes) -> Media:
    """A viewer's upload: JPEG, PNG or WebP (re-encoded without metadata, scaled down to MAX_SIDE) or a PDF (rebuilt
    from its pages). ValueError otherwise. Its text is never kept: an upload goes only to the page, never to Dom, his
    model or the plugin."""
    kind = sniff(data)
    if kind == "csv" or kind is None:
        kind = "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None
    if kind is None:
        raise ValueError("Only JPEG, PNG or WebP images and PDFs can be uploaded.")
    if kind == "pdf":
        return Media(kind, "upload.pdf", clean_pdf(data, text=False)[0], "")  # its text is never used: not read
    return Media(kind, "upload" + UPLOAD_EXTENSIONS[kind], clean_image(data, kind, scale=True), "")
