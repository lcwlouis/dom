"""Turns one document into pictures of its pages, or into a PDF, inside the throwaway container `dom.previews` starts for it.

Dom passes this file to `python3 -I -c`; it runs only there. The file arrives on stdin, its suffix as the argument and
`pdf` after it when a PDF is wanted. stdout gets one line of JSON, `{"sizes": [...], "more": bool}`, and then that many
bytes of JPEG, page after page; or `{"pdf": size}` and the PDF; or `{"error": "password" | "broken"}`. The container has no network and nothing of Dom's mounted, so the file is free to
be hostile: macros are switched off and links are not updated all the same, and Dom checks everything that comes back.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

PAGES = 20
WIDTH = 1200
HEIGHT = 2400  # a very tall page is made smaller instead
ENTRY_BYTES = 50_000_000  # a larger part of a workbook is left as it is
OOXML = (".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm")
ZIPPED = OOXML + (".odt", ".ods", ".odp")
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # an OOXML file in this wrapper is an encrypted one
WORK = "/tmp/dom"
SOFFICE = "/usr/bin/soffice"

# Macro execution off twice over, and no document may update what it links to (Writer: 0 is never; Calc: 1 is never).
SETTINGS = (
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),
    ("/org.openoffice.Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
    ("/org.openoffice.Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
    ("/org.openoffice.Office.Writer/Content/Update", "Link", "0"),
    ("/org.openoffice.Office.Calc/Content/Update", "Link", "1"),
)


class Refused(Exception):
    pass


def profile(folder: str) -> None:
    os.makedirs(f"{folder}/user", exist_ok=True)
    items = "".join(
        f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse"><value>{value}</value></prop></item>'
        for path, name, value in SETTINGS
    )
    with open(f"{folder}/user/registrymodifications.xcu", "w", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?><oor:items xmlns:oor="http://openoffice.org/2001/registry" '
                  f'xmlns:xs="http://www.w3.org/2001/XMLSchema">{items}</oor:items>')


def _one_page_wide(sheet: str) -> str:
    """A worksheet's XML set to print one page wide and as many tall as it needs, unless its author chose a fit."""
    if re.search(r"<(?:\w+:)?pageSetUpPr\b[^>]*\bfitToPage=", sheet):
        return sheet
    root = re.search(r"<worksheet\b[^>]*[^/]>", sheet)
    if root is None:  # a prefixed or unusual workbook is left as it is
        return sheet
    fit = '<pageSetUpPr fitToPage="1"/>'
    if found := re.search(r"<sheetPr\b[^>]*?(/?)>", sheet):
        if found[1]:
            sheet = sheet[:found.start()] + found[0][:-2] + f">{fit}</sheetPr>" + sheet[found.end():]
        else:
            end = sheet.index("</sheetPr>")  # pageSetUpPr is the last of sheetPr's parts
            sheet = sheet[:end] + fit + sheet[end:]
    else:
        sheet = sheet[:root.end()] + f"<sheetPr>{fit}</sheetPr>" + sheet[root.end():]
    if found := re.search(r"<pageSetup\b([^>]*?)/?>", sheet):
        kept = re.sub(r'\s(?:fitToWidth|fitToHeight|scale)="[^"]*"', "", found[1].rstrip("/"))
        return sheet[:found.start()] + f'<pageSetup{kept} fitToWidth="1" fitToHeight="0"/>' + sheet[found.end():]
    after = re.search(r"<(?:headerFooter|rowBreaks|colBreaks|customProperties|cellWatches|ignoredErrors|smartTags|drawing|"
                      r"legacyDrawing|legacyDrawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b|"
                      r"</worksheet>", sheet)
    if after is None:
        return sheet
    return sheet[:after.start()] + '<pageSetup fitToWidth="1" fitToHeight="0"/>' + sheet[after.start():]


def fit_sheets(source: str, target: str) -> str:
    """The workbook with every sheet one page wide, so columns are not cut across pages; the original if that fails."""
    try:
        with zipfile.ZipFile(source) as read, zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as write:
            for entry in read.infolist():
                if entry.file_size > ENTRY_BYTES:
                    return source
                data = read.read(entry)
                if re.fullmatch(r"xl/worksheets/[^/]+\.xml", entry.filename):
                    data = _one_page_wide(data.decode("utf-8")).encode("utf-8")
                write.writestr(entry.filename, data)
    except Exception:
        return source
    return target


def to_pdf(path: str, suffix: str) -> str:
    if suffix == ".pdf":
        return path
    with open(path, "rb") as handle:
        if suffix in OOXML and handle.read(8) == OLE:
            raise Refused("password")
    if suffix in ZIPPED and not zipfile.is_zipfile(path):  # LibreOffice would guess, and draw it as plain text
        raise Refused("broken")
    if suffix in (".xlsx", ".xlsm"):
        path = fit_sheets(path, f"{WORK}/fitted{suffix}")
    out = f"{WORK}/out"
    profile(f"{WORK}/profile")
    subprocess.run(
        [SOFFICE, "--headless", "--norestore", "--nolockcheck", f"-env:UserInstallation=file://{WORK}/profile",
         "--convert-to", "pdf", "--outdir", out, path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={"HOME": WORK, "PATH": "/usr/bin:/bin"}, check=False,
    )
    made = f"{out}/{os.path.splitext(os.path.basename(path))[0]}.pdf"
    if not os.path.isfile(made):
        raise Refused("broken")
    return made


def sizes(pdf: str) -> tuple[list[tuple[int, int]], bool]:
    """Each of the first pages' size in pixels, and whether there are more pages than that."""
    info = subprocess.run(["pdfinfo", "-f", "1", "-l", str(PAGES), pdf], capture_output=True, text=True,
                          errors="replace", check=False)
    if info.returncode != 0:
        raise Refused("password" if "Incorrect password" in info.stderr else "broken")
    total = re.search(r"^Pages:\s+(\d+)", info.stdout, re.M)
    turned = {int(n) for n, rot in re.findall(r"^Page\s+(\d+) rot:\s+(\d+)", info.stdout, re.M) if rot in ("90", "270")}
    found = []
    for number, width, height in re.findall(r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)", info.stdout, re.M):
        width, height = float(width), float(height)
        if int(number) in turned:
            width, height = height, width
        if width <= 0 or height <= 0:
            raise Refused("broken")
        scale = min(WIDTH / width, HEIGHT / height)
        found.append((max(1, round(width * scale)), max(1, round(height * scale))))
    if total is None or not found:
        raise Refused("broken")
    return found, int(total[1]) > PAGES


def pictures(pdf: str) -> tuple[list[bytes], bool]:
    wanted, more = sizes(pdf)
    pages = []
    for number, (width, height) in enumerate(wanted, 1):
        made = subprocess.run(
            ["pdftoppm", "-jpeg", "-jpegopt", "quality=80", "-f", str(number), "-l", str(number), "-scale-to-x",
             str(width), "-scale-to-y", str(height), pdf], capture_output=True, check=False,
        )
        if made.returncode != 0 or not made.stdout:
            raise Refused("broken")
        pages.append(made.stdout)
    return pages, more


def main() -> None:
    suffix = sys.argv[1]
    os.makedirs(WORK, exist_ok=True)
    source = f"{WORK}/document{suffix}"
    with open(source, "wb") as out:
        while chunk := sys.stdin.buffer.read(1 << 20):
            out.write(chunk)
    try:
        made = to_pdf(source, suffix)
        if sys.argv[2:] == ["pdf"]:
            sizes(made)  # refuses one that is locked or has no pages
            sys.stdout.buffer.write(json.dumps({"pdf": os.path.getsize(made)}).encode() + b"\n")
            with open(made, "rb") as pdf:
                shutil.copyfileobj(pdf, sys.stdout.buffer)
            return
        pages, more = pictures(made)
    except Refused as error:
        sys.stdout.write(json.dumps({"error": str(error)}) + "\n")
        return
    sys.stdout.buffer.write(json.dumps({"sizes": [len(page) for page in pages], "more": more}).encode() + b"\n")
    for page in pages:
        sys.stdout.buffer.write(page)


if __name__ == "__main__":
    main()
