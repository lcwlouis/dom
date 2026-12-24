"""A made-up PDF form with a field of each kind, for tests."""

from __future__ import annotations

from io import BytesIO

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject, TextStringObject,
)


def _name(text):
    return NameObject(text)


def form_pdf(*, sig: bool = False, password: str | None = None) -> bytes:
    """A one-page form: `full_name` (text), `agree` (tick), `size` (S or M), `colour` (red or blue radio buttons)."""
    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)

    def stream():
        picture = StreamObject()
        picture.set_data(b"")
        picture.update({_name("/Type"): _name("/XObject"), _name("/Subtype"): _name("/Form"),
                        _name("/BBox"): ArrayObject([NumberObject(n) for n in (0, 0, 10, 10)])})
        return writer._add_object(picture)

    def states(*names):
        return DictionaryObject({_name("/N"): DictionaryObject({_name(f"/{name}"): stream() for name in (*names, "Off")})})

    def widget(extra, y):
        entry = DictionaryObject({
            _name("/Type"): _name("/Annot"), _name("/Subtype"): _name("/Widget"),
            _name("/Rect"): ArrayObject([NumberObject(n) for n in (10, y, 200, y + 15)]),
        })
        entry.update(extra)
        return writer._add_object(entry)

    def named(kind, name, **extra):
        return {_name("/FT"): _name(f"/{kind}"), _name("/T"): TextStringObject(name),
                _name("/DA"): TextStringObject("/Helv 10 Tf 0 g"), **extra}

    name = widget(named("Tx", "full_name"), 250)
    tick = widget({**named("Btn", "agree"), _name("/AS"): _name("/Off"), _name("/AP"): states("Yes")}, 220)
    choice = widget({**named("Ch", "size"), _name("/Opt"): ArrayObject([TextStringObject("S"), TextStringObject("M")])}, 190)
    radio = writer._add_object(DictionaryObject({**named("Btn", "colour"), _name("/Ff"): NumberObject(1 << 15)}))
    kids = [
        widget({_name("/Parent"): radio, _name("/AS"): _name("/Off"), _name("/AP"): states(colour)}, 150 - at * 20)
        for at, colour in enumerate(("red", "blue"))
    ]
    radio.get_object()[_name("/Kids")] = ArrayObject(kids)
    page[_name("/Annots")] = ArrayObject([name, tick, choice, *kids])
    fields = [name, tick, choice, radio]
    if sig:
        signature = widget({**named("Sig", "signature"), _name("/V"): DictionaryObject({_name("/Type"): _name("/Sig")})}, 20)
        page[_name("/Annots")].append(signature)
        fields.append(signature)
    font = writer._add_object(DictionaryObject({
        _name("/Type"): _name("/Font"), _name("/Subtype"): _name("/Type1"), _name("/BaseFont"): _name("/Helvetica"),
    }))
    writer._root_object[_name("/AcroForm")] = writer._add_object(DictionaryObject({
        _name("/Fields"): ArrayObject(fields),
        _name("/DR"): DictionaryObject({_name("/Font"): DictionaryObject({_name("/Helv"): font})}),
    }))
    if password is not None:
        writer.encrypt(password)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def pages_pdf(count: int) -> bytes:
    """`count` blank pages, each a different width so their order can be told."""
    writer = PdfWriter()
    for number in range(count):
        writer.add_blank_page(100 + number, 100)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()
