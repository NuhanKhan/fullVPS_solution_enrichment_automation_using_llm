"""Small PDFs built in memory for the PDF text tests. Made up text, never client data."""

import io

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

HELVETICA_FONT = DictionaryObject({
    NameObject("/Type"): NameObject("/Font"),
    NameObject("/Subtype"): NameObject("/Type1"),
    NameObject("/BaseFont"): NameObject("/Helvetica"),
})

# Maps the bytes A-Z to the Cyrillic letters U+0410 to U+0429, so a plain content stream
# extracts as non-Latin text
CYRILLIC_TO_UNICODE = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CMapName /Custom def
/CMapType 2 def
1 begincodespacerange
<00> <FF>
endcodespacerange
1 beginbfrange
<41> <5A> <0410>
endbfrange
endcmap
CMapName currentdict /CMap defineresource pop
end
end
"""


def make_pdf(pages: list[list[str] | None] | None = None) -> bytes:
    """A PDF with one text block per line. A None page is blank, no content stream at all."""

    if pages is None:
        pages = [["hello world"]]

    writer = PdfWriter()
    font_ref = writer._add_object(HELVETICA_FONT)
    for lines in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        })
        if lines is None:
            continue
        content = "BT /F1 10 Tf 72 720 Td 12 TL\n"
        for line in lines:
            content += f"({line}) Tj T*\n"
        content += "ET"
        stream = DecodedStreamObject()
        stream.set_data(content.encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def make_cyrillic_pdf() -> bytes:
    """A one page PDF whose text layer extracts as the Cyrillic letters A to E."""

    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    cmap = DecodedStreamObject()
    cmap.set_data(CYRILLIC_TO_UNICODE)
    font[NameObject("/ToUnicode")] = writer._add_object(cmap)
    font_ref = writer._add_object(font)

    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 72 720 Td (ABCDE) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def break_xref(pdf: bytes) -> bytes:
    """Move the startxref offset, which makes pypdf log a warning to stderr and still read the page."""

    return pdf.replace(b"startxref\n", b"startxref\n9", 1)
