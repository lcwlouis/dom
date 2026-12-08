"""Files a plugin page hands to Dom (plugins-as-builds spec §7): checked by content, never by name, and images
re-encoded so nothing but their pixels is kept (no EXIF, GPS, ICC profile or text chunks)."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

MAX_SIDE = 4096
PDF_PAGES = 50
TEXT_LIMIT = 20_000  # characters of a file's text that the private-text and leak checks read
CSV_ROWS = 20_000
EXTENSIONS = {"png": (".png",), "jpeg": (".jpg", ".jpeg"), "pdf": (".pdf",), "csv": (".csv",)}
IMAGES = {"png": "PNG", "jpeg": "JPEG"}
_STEM = re.compile(r"[^A-Za-z0-9 _-]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class Media:
    kind: str  # png, jpeg, pdf or csv
    filename: str
    data: bytes  # what is sent: an image re-encoded, a PDF or CSV as given
    text: str  # what the private-text and leak checks read: a PDF's or CSV's text, nothing for an image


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


def clean_image(data: bytes, kind: str) -> bytes:
    """The image's pixels in a new file of the same format, at most MAX_SIDE a side. ValueError for anything else."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != IMAGES[kind]:
                raise ValueError("The image isn't what it looks like.")
            width, height = image.size  # read from the header, before any pixels are decoded
            if not 0 < width <= MAX_SIDE or not 0 < height <= MAX_SIDE:
                raise ValueError(f"Images can be at most {MAX_SIDE} px a side.")
            image.load()
            alpha = kind == "png" and (image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info)
            pixels = image.convert("RGBA" if alpha else "RGB")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError) as error:
        raise ValueError("The image couldn't be read.") from error
    pixels.info = {}  # nothing of the original's metadata goes into the new file
    out = io.BytesIO()
    pixels.save(out, IMAGES[kind], **({"quality": 90} if kind == "jpeg" else {}))
    return out.getvalue()


def pdf_text(data: bytes) -> str:
    """The text of a PDF that parses, isn't encrypted and has at most PDF_PAGES pages. ValueError otherwise."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDFs can't be posted.")
        if not 0 < len(reader.pages) <= PDF_PAGES:
            raise ValueError(f"A PDF can have at most {PDF_PAGES} pages.")
        text = ""
        for page in reader.pages:
            text += (page.extract_text() or "") + "\n"
            if len(text) >= TEXT_LIMIT:
                break
    except ValueError:
        raise
    except Exception as error:  # pypdf raises many kinds for a broken file
        raise ValueError("The PDF couldn't be read.") from error
    return text[:TEXT_LIMIT]


def csv_text(data: bytes) -> str:
    text = data.decode("utf-8")
    try:
        for count, _ in enumerate(csv.reader(io.StringIO(text)), 1):
            if count > CSV_ROWS:
                raise ValueError(f"A CSV can have at most {CSV_ROWS} rows.")
    except csv.Error as error:
        raise ValueError("The CSV couldn't be read.") from error
    return text[:TEXT_LIMIT]


def filename(name: str, kind: str) -> str:
    """A plain file name for `kind`. A name whose extension says another kind is refused (a PNG named .pdf)."""
    stem, dot, extension = name.strip().rpartition(".")
    if not dot:
        stem, extension = extension, ""
    elif "." + extension.lower() not in EXTENSIONS[kind]:
        raise ValueError(f"The file is a {kind.upper()}, not a .{extension}.")
    stem = " ".join(_STEM.sub("", stem).split())[:40] or "page"
    return stem + EXTENSIONS[kind][0]


def prepare_send(data: bytes, name: str) -> Media:
    """A page's file for its chat: PNG or JPEG (re-encoded), PDF or CSV. ValueError says why not."""
    kind = sniff(data)
    if kind is None:
        raise ValueError("Only PNG, JPEG, PDF or CSV files can be posted.")
    named = filename(name, kind)
    if kind in IMAGES:
        return Media(kind, named, clean_image(data, kind), "")
    return Media(kind, named, data, pdf_text(data) if kind == "pdf" else csv_text(data))
