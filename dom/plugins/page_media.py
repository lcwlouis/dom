"""Files a plugin page hands to Dom (plugins-as-builds spec §7): checked by content, never by name, and rebuilt so
nothing but their content is kept. An image keeps only its pixels (no EXIF, GPS, ICC profile or text chunks), a PDF
only its pages (no document info, XMP, embedded files, forms, annotations or actions), and a CSV only its cells, with
any cell a spreadsheet would run as a formula made plain text."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 4096
MAX_PIXELS = 40_000_000  # an image past this isn't decoded at all
MAX_RATIO = 20  # Telegram refuses photos longer than this to one side
PDF_PAGES = 50
CSV_ROWS = 20_000
EXTENSIONS = {"png": (".png",), "jpeg": (".jpg", ".jpeg"), "pdf": (".pdf",), "csv": (".csv",)}
IMAGES = {"png": "PNG", "jpeg": "JPEG"}  # what a page may post
UPLOAD_IMAGES = {**IMAGES, "webp": "WEBP"}  # what a viewer may upload
FORMATS = UPLOAD_IMAGES
UPLOAD_EXTENSIONS = {"png": ".png", "jpeg": ".jpg", "webp": ".webp", "pdf": ".pdf"}
_STEM = re.compile(r"[^A-Za-z0-9 _-]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FORMULA = re.compile(r"[=+@\t\r]|-(?![0-9.])")  # a spreadsheet would run a cell that starts so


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
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "csv" if text.strip() and not _CONTROL.search(text) else None


def clean_image(data: bytes, kind: str, *, scale: bool = False) -> bytes:
    """The image's pixels, upright, in a new file of the same format. Past MAX_SIDE a side, or more than MAX_RATIO
    times as long as wide, it is refused, or with `scale` shrunk to MAX_SIDE. ValueError for anything else."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != FORMATS[kind]:
                raise ValueError("The image isn't what it looks like.")
            width, height = image.size  # read from the header, before any pixels are decoded
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                raise ValueError("The image is too large.")
            if not scale and (width > MAX_SIDE or height > MAX_SIDE):
                raise ValueError(f"Images can be at most {MAX_SIDE} px a side.")
            if not scale and max(width, height) > MAX_RATIO * min(width, height):
                raise ValueError(f"Images can be at most {MAX_RATIO} times as long as they are wide.")
            image.load()
            alpha = kind != "jpeg" and (image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info)
            upright = ImageOps.exif_transpose(image)  # a phone photo's orientation, before its EXIF goes
            pixels = upright.convert("RGBA" if alpha else "RGB")
            if scale:
                pixels.thumbnail((MAX_SIDE, MAX_SIDE))
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError) as error:
        raise ValueError("The image couldn't be read.") from error
    pixels.info = {}  # nothing of the original's metadata goes into the new file
    out = io.BytesIO()
    pixels.save(out, FORMATS[kind], **({"quality": 90} if kind != "png" else {}))
    return out.getvalue()


def clean_pdf(data: bytes) -> tuple[bytes, str]:
    """A PDF rebuilt from its pages alone, and all its page text. Nothing else of the original goes along: no document
    info or XMP, no embedded files, no forms, annotations or links, no document or page actions (JavaScript,
    OpenAction, AA). ValueError for one that doesn't parse, is encrypted or has more than PDF_PAGES pages."""
    from pypdf import PdfReader, PdfWriter

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDFs aren't taken.")
        if not 0 < len(reader.pages) <= PDF_PAGES:
            raise ValueError(f"A PDF can have at most {PDF_PAGES} pages.")
        writer = PdfWriter()
        text = []
        for page in reader.pages:
            text.append(page.extract_text() or "")
            added = writer.add_page(page)
            for key in ("/Annots", "/AA", "/Metadata", "/PieceInfo"):
                if key in added:
                    del added[key]
        out = io.BytesIO()
        writer.write(out)
    except ValueError:
        raise
    except Exception as error:  # pypdf raises many kinds for a broken file
        raise ValueError("The PDF couldn't be read.") from error
    return out.getvalue(), "\n".join(text)


def clean_csv(data: bytes) -> tuple[bytes, str]:
    """The CSV rewritten, with each cell a spreadsheet would run as a formula (=, +, -, @, tab, return) prefixed with
    an apostrophe, and all of its text."""
    text = data.decode("utf-8")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    try:
        for count, row in enumerate(csv.reader(io.StringIO(text)), 1):
            if count > CSV_ROWS:
                raise ValueError(f"A CSV can have at most {CSV_ROWS} rows.")
            writer.writerow(["'" + cell if _FORMULA.match(cell) else cell for cell in row])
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
        return Media(kind, "upload.pdf", clean_pdf(data)[0], "")
    return Media(kind, "upload" + UPLOAD_EXTENSIONS[kind], clean_image(data, kind, scale=True), "")
