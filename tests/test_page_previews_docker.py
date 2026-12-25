"""Page pictures against real Docker, with made-up booby-trapped documents. Skipped unless the image is already built
(`dom build-page-images`): the test never builds or pulls it."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import struct
import subprocess
import zipfile
import zlib

import pytest

from dom.previews import SCRIPT, Converter, Failed, image


def _built() -> str | None:
    if not shutil.which("docker"):
        return None
    try:
        found = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image.tag()],
                               capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return found.stdout.strip() if found.returncode == 0 else None


IMAGE = _built()
REQUIRE_IMAGE = os.environ.get("DOM_TEST_REQUIRE_PAGE_IMAGE") == "1"
pytestmark = pytest.mark.skipif(IMAGE is None and not REQUIRE_IMAGE, reason="Docker or the page image is not here")


@pytest.fixture(autouse=True)
def _need_image():
    if IMAGE is None:
        pytest.fail("Docker or the page image is not built here")

# Made inside the container: a picture and a text file a document might try to pull in.
CANARIES = """
import struct, zlib
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
png = b"\\x89PNG\\r\\n\\x1a\\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)) + chunk(
    b"IDAT", zlib.compress((b"\\x00" + b"\\xff\\x00\\x00" * 64) * 64)) + chunk(b"IEND", b"")
open("/tmp/canary.png", "wb").write(png)
open("/tmp/canary.txt", "w").write("CANARYFILE")
"""
PERMISSIVE = (
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "0"),
    ("/org.openoffice.Office.Common/Security/Scripting", "DisableMacrosExecution", "false"),
)


def probed(data: bytes, suffix: str, steps: str, *, permissive: bool = False) -> str:
    """Run `steps` on the document inside Dom's own container, with Dom's own script loaded as `lib`."""
    settings = f"lib['SETTINGS'] = {PERMISSIVE!r}\n" if permissive else ""
    probe = (
        f"lib = {{'__name__': 'lib'}}\nexec({SCRIPT!r}, lib)\n{CANARIES}\n{settings}"
        "import os, subprocess, sys\n"
        "os.makedirs(lib['WORK'], exist_ok=True)\n"
        "source = lib['WORK'] + '/document' + sys.argv[1]\n"
        "open(source, 'wb').write(sys.stdin.buffer.read())\n" + steps
    )
    argv = Converter("dom.pages.run=test", None).argv(IMAGE, suffix, "dom-pages-test", script=probe)
    done = subprocess.run(["docker", *argv], input=data, capture_output=True, timeout=120, check=False)
    assert done.returncode == 0, done.stdout[-500:]
    return done.stdout.decode()


def seen(data: bytes, suffix: str, *, permissive: bool = False) -> tuple[str, int]:
    """The converted document's text and how many pictures are in it."""
    steps = (
        "pdf = lib['to_pdf'](source, sys.argv[1])\n"
        "print(subprocess.run(['pdftotext', '-layout', pdf, '-'], capture_output=True, text=True).stdout)\n"
        "rows = subprocess.run(['pdfimages', '-list', pdf], capture_output=True, text=True).stdout.splitlines()[2:]\n"
        "print('PICTURES', len(rows))\n"
    )
    text, _, pictures = probed(data, suffix, steps, permissive=permissive).rpartition("PICTURES ")
    return text, int(pictures)


def macro_ran_when_asked(data: bytes, *, permissive: bool = False, wait: float = 25) -> float | None:
    """Open the document and ask for its macro by name. LibreOffice fires no on-open event without a screen, so this is
    the way to show that the macro is a working one, and that Dom's settings stop it even when something calls it.
    Returns the seconds until it ran, or None if it had not after `wait`."""
    steps = (
        "lib['profile'](lib['WORK'] + '/profile')\n"
        "import time\n"
        "started = time.monotonic()\n"
        "office = subprocess.Popen([lib['SOFFICE'], '--headless', '--norestore', '-env:UserInstallation=file://' + lib['WORK'] + "
        "'/profile', source, 'vnd.sun.star.script:Standard.Module1.Main?language=Basic&location=document'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={'HOME': lib['WORK'], 'PATH': '/usr/bin:/bin'})\n"
        f"while not os.path.exists('/tmp/ran') and time.monotonic() - started < {wait}:\n"
        "    time.sleep(0.1)\n"
        "print('RAN', time.monotonic() - started if os.path.exists('/tmp/ran') else '')\n"
        "office.kill()\n"
    )
    seconds = probed(data, ".odt", steps, permissive=permissive).rpartition("RAN")[2].strip()
    return float(seconds) if seconds else None


def convert(data: bytes, suffix: str):
    return asyncio.run(Converter("dom.pages.run=test", asyncio.create_subprocess_exec).convert(IMAGE, suffix, data))


def archive(parts: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as made:
        for name, content in parts.items():
            made.writestr(name, content)
    return out.getvalue()


NS = " ".join(f'xmlns:{key}="{value}"' for key, value in {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "svg": "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0",
    "script": "urn:oasis:names:tc:opendocument:xmlns:script:1.0",
    "of": "urn:oasis:names:tc:opendocument:xmlns:of:1.2",
    "xlink": "http://www.w3.org/1999/xlink",
}.items())


def open_document(kind: str, body: str, *, scripts: str = "", extra: dict | None = None) -> bytes:
    mime = f"application/vnd.oasis.opendocument.{kind}"
    parts = {
        "mimetype": mime,
        "content.xml": f'<?xml version="1.0"?><office:document-content {NS} office:version="1.2">{scripts}'
                       f"<office:body><office:{kind}>{body}</office:{kind}></office:body></office:document-content>",
        **(extra or {}),
    }
    entries = "".join(f'<manifest:file-entry manifest:full-path="{name}" manifest:media-type="text/xml"/>'
                      for name in parts if name != "mimetype")
    parts["META-INF/manifest.xml"] = (
        '<?xml version="1.0"?><manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
        f'<manifest:file-entry manifest:full-path="/" manifest:media-type="{mime}"/>{entries}</manifest:manifest>'
    )
    return archive(parts)


def with_macro() -> bytes:
    module = (
        '<?xml version="1.0"?><!DOCTYPE script:module PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">'
        '<script:module xmlns:script="http://openoffice.org/2000/script" script:name="Module1" script:language="StarBasic">'
        "Sub Main\n ThisComponent.getText().getEnd().setString(&quot;MACRO&quot; &amp; &quot;RAN&quot;)\n"
        " Open &quot;/tmp/ran&quot; For Output As #1\n Print #1, 1\n Close #1\nEnd Sub</script:module>"
    )
    library = ('<?xml version="1.0"?><!DOCTYPE library:library PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "library.dtd">'
               '<library:library xmlns:library="http://openoffice.org/2000/library" library:name="Standard" '
               'library:readonly="false" library:passwordprotected="false"><library:element library:name="Module1"/></library:library>')
    libraries = ('<?xml version="1.0"?><!DOCTYPE library:libraries PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "libraries.dtd">'
                 '<library:libraries xmlns:library="http://openoffice.org/2000/library" xmlns:xlink="http://www.w3.org/1999/xlink">'
                 '<library:library library:name="Standard" library:link="false"/></library:libraries>')
    scripts = ('<office:scripts><office:event-listeners><script:event-listener script:language="ooo:script" '
               'script:event-name="dom:load" xlink:type="simple" '
               'xlink:href="vnd.sun.star.script:Standard.Module1.Main?language=Basic&amp;location=document"/>'
               "</office:event-listeners></office:scripts>")
    return open_document("text", "<text:p>Made-up letter.</text:p>", scripts=scripts, extra={
        "Basic/script-lc.xml": libraries, "Basic/Standard/script-lb.xml": library, "Basic/Standard/Module1.xml": module,
    })


def linking() -> bytes:
    picture = ('<draw:frame svg:width="4cm" svg:height="4cm" text:anchor-type="as-char">'
               '<draw:image xlink:href="file:///tmp/canary.png" xlink:type="simple" xlink:show="embed" '
               'xlink:actuate="onLoad"/></draw:frame>')
    remote = picture.replace("file:///tmp/canary.png", "http://192.0.2.1/outside.png")
    section = ('<text:section text:name="Linked"><text:section-source xlink:href="file:///tmp/canary.txt" '
               'text:filter-name="Text"/><text:p>Nothing linked yet.</text:p></text:section>')
    return open_document("text", f"<text:p>Made-up letter.{picture}{remote}</text:p>{section}")


def fetching_sheet() -> bytes:
    cell = ('<table:table-cell table:formula="of:=COM.MICROSOFT.WEBSERVICE(&quot;{url}&quot;)" office:value-type="string"/>')
    rows = "".join(f"<table:table-row>{cell.format(url=url)}</table:table-row>"
                   for url in ("file:///tmp/canary.txt", "http://192.0.2.1/outside"))
    return open_document("spreadsheet", f'<table:table table:name="Sheet1">{rows}</table:table>')


def test_a_macro_that_runs_on_opening_does_not_run():
    seconds = macro_ran_when_asked(with_macro(), permissive=True)
    assert seconds is not None  # the trap is a working one
    assert macro_ran_when_asked(with_macro(), wait=max(8, 4 * seconds)) is None  # given far longer, it still hasn't run
    text, _ = seen(with_macro(), ".odt")
    assert "Made-up letter." in text and "MACRORAN" not in text


def embedded_picture() -> bytes:
    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c4944415408d763f8cfc000000301"
                        "010018dd8db00000000049454e44ae426082")
    frame = ('<draw:frame svg:width="4cm" svg:height="4cm" text:anchor-type="as-char">'
             '<draw:image xlink:href="Pictures/a.png" xlink:type="simple"/></draw:frame>')
    return open_document("text", f"<text:p>{frame}</text:p>", extra={"Pictures/a.png": png})


# LibreOffice refuses outside content in a conversion by itself, so relaxing Dom's settings does not make these two
# traps load: they check the outcome, not which wall stopped it.
def test_no_linked_picture_or_file_is_loaded():
    assert seen(embedded_picture(), ".odt")[1] == 1  # a picture that is there is counted
    text, pictures = seen(linking(), ".odt")
    assert "Made-up letter." in text and "CANARYFILE" not in text and pictures == 0


def test_a_formula_that_fetches_gets_nothing():
    assert "CANARYFILE" not in seen(fetching_sheet(), ".ods")[0]


def workbook() -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.append([f"Column {n}" for n in range(1, 31)])
    sheet.append(list(range(1, 31)))
    sheet["A3"] = "=SUM(A2:AD2)"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_a_wide_sheet_fits_one_page_wide_and_shows_its_sums():
    text, _ = seen(workbook(), ".xlsx")
    assert "465" in text  # a formula Dom's own tools save with no stored result
    pages, more = convert(workbook(), ".xlsx")
    assert len(pages) == 1 and not more


def test_words_and_sheets_become_pdfs_with_every_page():
    from pypdf import PdfReader

    from dom import workspace

    converter = Converter("dom.pages.run=test", asyncio.create_subprocess_exec)
    words, _ = asyncio.run(workspace.make_document("# Notice\n\n" + "\n\n".join(f"Line {n}: 你好" for n in range(1500))))
    made = PdfReader(io.BytesIO(asyncio.run(converter.pdf(IMAGE, ".docx", words))))
    assert len(made.pages) > 20 and "Notice" in made.pages[0].extract_text()  # more than is ever drawn as pictures
    assert "Line 1499: 你好" in made.pages[-1].extract_text()
    sheet = PdfReader(io.BytesIO(asyncio.run(converter.pdf(IMAGE, ".xlsx", workbook()))))
    assert len(sheet.pages) == 1 and "465" in sheet.pages[0].extract_text()


def bomb() -> bytes:
    """A Word file of a few megabytes that unpacks to gigabytes of text."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as made:
        made.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        made.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        with made.open("word/document.xml", "w", force_zip64=True) as body:
            body.write(b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>')
            block = b"<w:p><w:r><w:t>" + b"made up " * 200 + b"</w:t></w:r></w:p>"
            for _ in range(600_000):
                body.write(block)
            body.write(b"</w:body></w:document>")
    return out.getvalue()


def test_a_bomb_and_broken_files_are_refused_and_nothing_is_left_behind():
    for data, suffix in ((bomb(), ".docx"), (b"not a zip at all", ".docx"), (b"%PDF-1.7 junk", ".pdf"),
                         (archive({"word/nothing.xml": "x"}), ".docx"), (struct.pack(">I", 0) + zlib.compress(b"x"), ".xlsx")):
        with pytest.raises(Failed) as refused:
            pages, _ = convert(data, suffix)
            raise AssertionError(f"{suffix} drew {len(pages)} pages")
        assert refused.value.reason in ("broken", "big")
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=dom.pages.run=test"], capture_output=True, text=True,
                          check=True)
    assert left.stdout.strip() == ""


def test_an_encrypted_office_file_says_so():
    with pytest.raises(Failed) as refused:
        convert(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(600), ".docx")
    assert refused.value.reason == "password"
