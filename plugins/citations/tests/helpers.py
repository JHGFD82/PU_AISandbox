"""What the citations plugin's tests share: small Word files with Zotero citations in them.

Imported as ``from plugins.citations.tests.helpers import ...``.
"""

from __future__ import annotations


# ── Word files with Zotero citations in them ────────────────────────────────
# Small, hand-built .docx files (a .docx is a zip of XML parts), so that the
# tests say exactly what is in the document and nothing else is.

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def work(number: int, family: str, title: str, year: str, **more) -> dict:
    """One source as Zotero stores it, for building a citation field."""
    data = {"id": number, "type": "book", "title": title, "author": [{"family": family, "given": "Ann"}],
            "issued": {"date-parts": [[year]]}, "publisher": "Press", "publisher-place": "Leiden"}
    data.update(more)
    return data


def run(text: str) -> str:
    """A run of ordinary text."""
    return f'<w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r>'


def zotero_citation(printed: str, *items: tuple) -> str:
    """The runs of one Zotero citation field: what it shows, and the data behind it.

    Args:
        printed: The words shown on the page, e.g. ``"(Scheid 2006, 289)"``.
        items: ``(work, locator)`` pairs, ``work`` as built by ``work()``.
    """
    import json

    cited = [{"id": w["id"], "itemData": w, **({"locator": loc, "label": "page"} if loc else {})} for w, loc in items]
    instr = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps({"citationID": "x", "properties": {}, "citationItems": cited})
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve">{_xml_escape(instr)}</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:t>{_xml_escape(printed)}</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def paragraph(*runs: str, style: str | None = None) -> str:
    props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{props}{''.join(runs)}</w:p>"


def zotero_bibliography(*entries: str) -> str:
    """A bibliography the way Zotero writes it: one field spanning every entry's paragraph."""
    paras = []
    for i, entry in enumerate(entries):
        opening = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> ADDIN ZOTERO_BIBL {} </w:instrText></w:r>'
                   '<w:r><w:fldChar w:fldCharType="separate"/></w:r>') if i == 0 else ""
        closing = '<w:r><w:fldChar w:fldCharType="end"/></w:r>' if i == len(entries) - 1 else ""
        paras.append(paragraph(opening, run(entry), closing))
    return "".join(paras)


def footnote_reference(number: int) -> str:
    return f'<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteReference w:id="{number}"/></w:r>'


def footnote(number: int, *runs: str) -> str:
    return (f'<w:footnote w:id="{number}"><w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr>'
            '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r>'
            f'{run(" ")}{"".join(runs)}</w:p></w:footnote>')


def citation_docx(path, body: str, footnotes: str | None = None) -> str:
    """Write a small .docx to *path*; *footnotes* is the notes' XML, or ``None`` for a file with no footnotes part."""
    import zipfile

    ct = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
          '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
          + ('<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>' if footnotes is not None else "")
          + "</Types>")
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            + ('<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>' if footnotes is not None else "")
            + "</Relationships>")
    styles = (f'<w:styles xmlns:w="{_W}"><w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style></w:styles>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>')
        z.writestr("word/_rels/document.xml.rels", rels)
        z.writestr("word/styles.xml", styles)
        if footnotes is not None:
            z.writestr("word/footnotes.xml", f'<w:footnotes xmlns:w="{_W}">'
                       '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                       '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                       f"{footnotes}</w:footnotes>")
    return str(path)
