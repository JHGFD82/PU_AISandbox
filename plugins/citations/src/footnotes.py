"""Turns the citations in a Word document, such as (Scheid 2006, 289), into footnotes in a chosen standard (Chicago by default).

This file does the Word side of the work and nothing else: it finds the
citations, shows what the AI model needs to see, and makes the changes in the
file. It never talks to the model itself. ``services/citation_service.py`` does
that, which is why this file can be tested with no network at all.

How the pieces fit together:

1. ``CitationDocument(path)`` opens the Word file and finds every citation.
   Citations written with Zotero (the reference manager's Word plug-in) are
   "fields": the words on the page are backed by hidden data that names the
   book or article, its publisher, its page and so on. That hidden data is what
   the model is shown, so it never has to guess a publisher.
2. ``prompt_for()`` builds the request for a group of citations.
3. The model replies with one *edit* per citation: the text of a footnote. It
   never sees or writes Word's internal markup, so it cannot damage the file.
4. ``apply()`` makes the edits. A citation in the running text becomes a real
   footnote. A citation that is already inside a footnote becomes ordinary
   text in that footnote, because a footnote cannot hold another footnote.
5. ``save()`` writes the new .docx.

Only Zotero citations are recognised. A reference typed by hand, such as
"(Scheid 2006, 289)" with no Zotero field behind it, is left as it is.
"""

from __future__ import annotations

import copy
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML = "http://www.w3.org/XML/1998/namespace"
NS = {"w": W}

FOOTNOTES_PART = "word/footnotes.xml"
DOCUMENT_PART = "word/document.xml"
_FOOTNOTES_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
_FOOTNOTES_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"


def _q(tag: str) -> str:
    return f"{{{W}}}{tag}"


class CitationError(Exception):
    """Raised when a document can't be read as a Word file with citations in it."""


# ---------------------------------------------------------------- reading the document

def _run_text(run) -> str:
    """The words a run shows on the page (not field codes, not deleted text)."""
    return "".join(t.text or "" for t in run.iter(_q("t")))


def _top_level_fields(paragraph):
    """Every complete field in a paragraph that isn't inside another field.

    A field is Word's way of keeping hidden data behind visible words. It is
    written as a run that opens the field, runs holding the hidden code, runs
    holding the words shown, and a run that closes it.

    Returns:
        One dictionary per field: ``runs`` (every run from the opening to the
        closing one), ``instr`` (the hidden code) and ``result`` (the words
        shown on the page).
    """
    found, stack = [], []
    for run in paragraph.iter(_q("r")):
        fld = run.find("w:fldChar", NS)
        kind = fld.get(_q("fldCharType")) if fld is not None else None
        if kind == "begin":
            stack.append({"runs": [run], "instr": "", "result": "", "phase": "instr"})
            continue
        if not stack:
            continue
        top = stack[-1]
        top["runs"].append(run)
        if kind == "separate":
            top["phase"] = "result"
        elif kind == "end":
            done = stack.pop()
            if stack:
                stack[-1]["runs"].extend(done["runs"])
            else:
                found.append(done)
        elif top["phase"] == "instr":
            top["instr"] += "".join(x.text or "" for x in run.iter(_q("instrText")))
        else:
            top["result"] += _run_text(run)
    return found


def _is_zotero_citation(fld) -> bool:
    return "ZOTERO_ITEM" in fld["instr"]


def _zotero_items(instr: str) -> list:
    """The sources a Zotero citation points at, with their page numbers and so on."""
    start = instr.find("{")
    if start < 0:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(instr[start:])
    except ValueError:
        return []
    return data.get("citationItems", [])


_KEPT_DETAILS = (
    "type", "author", "editor", "translator", "title", "title-short", "container-title", "collection-title",
    "volume", "issue", "number-of-volumes", "page", "edition", "publisher", "publisher-place", "event-place",
    "issued", "original-date", "DOI", "URL", "genre", "note",
)


def _source_details(item_data: dict) -> dict:
    """The parts of a Zotero record worth showing the model."""
    return {k: item_data[k] for k in _KEPT_DETAILS if k in item_data}


def _paragraph_style(p) -> str:
    e = p.find("w:pPr/w:pStyle", NS)
    return e.get(_q("val")) if e is not None else "Normal"


def _bibliography_paragraphs(paragraphs) -> list[bool]:
    """Which paragraphs belong to the bibliography, so their citations are left alone.

    Zotero writes the whole bibliography as one field that spans many
    paragraphs, so a paragraph inside that field is part of it. A paragraph
    styled as a bibliography entry counts too, for a bibliography typed or
    pasted by hand.
    """
    flags, stack = [], []
    for p in paragraphs:
        flagged = any(stack) or any(word in _paragraph_style(p).lower() for word in ("bibliograph", "literatur"))
        for run in p.iter(_q("r")):
            fld = run.find("w:fldChar", NS)
            kind = fld.get(_q("fldCharType")) if fld is not None else None
            if kind == "begin":
                stack.append(False)
            elif kind == "end" and stack:
                stack.pop()
            elif stack and any("ZOTERO_BIBL" in (i.text or "") for i in run.iter(_q("instrText"))):
                stack[-1] = True
                flagged = True
        flags.append(flagged or any(stack))
    return flags


def _body_paragraphs(root):
    body = root.find("w:body", NS)
    return body.xpath("./w:p | ./w:tbl//w:p", namespaces=NS)


def count_citations(path) -> int:
    """How many Zotero citations a Word file holds, counting those inside footnotes too.

    Used when a document is attached, to decide whether to offer turning its
    citations into footnotes. A file that is not a Word document, or has
    nothing to convert, counts as none; this never raises.

    Args:
        path: The .docx file.

    Returns:
        The number of citations that could be converted, or 0.
    """
    try:
        document = CitationDocument(path)
        return len(document.sites)
    except Exception:  # noqa: BLE001 - "not a usable Word file" and "no citations" look the same to the caller
        return 0


# ---------------------------------------------------------------- the document

@dataclass
class Result:
    """What converting a document did.

    Attributes:
        converted: How many citations were changed.
        total: How many citations were found.
        new_footnotes: How many became new footnotes in the running text.
        inline: How many, already inside a footnote, became plain text there.
        problems: Plain-English notes on anything left alone or worth a look.
        details: One line per change, for a report the person can read.
    """

    converted: int = 0
    total: int = 0
    new_footnotes: int = 0
    inline: int = 0
    problems: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)


class CitationDocument:
    """A Word file opened for turning its citations into footnotes.

    Args:
        path: The .docx file.

    Raises:
        CitationError: If the file can't be read as a Word document.
    """

    def __init__(self, path):
        try:
            with zipfile.ZipFile(path) as z:
                self._order = [i.filename for i in z.infolist()]
                self._parts = {name: z.read(name) for name in self._order}
            self._document = etree.ElementTree(etree.fromstring(self._parts[DOCUMENT_PART]))
        except (zipfile.BadZipFile, KeyError, OSError, etree.XMLSyntaxError) as e:
            raise CitationError(f"'{Path(path).name}' could not be read as a Word document.") from e
        if FOOTNOTES_PART in self._parts:
            self._footnotes = etree.fromstring(self._parts[FOOTNOTES_PART])
        else:
            self._footnotes = None  # made when the first footnote is needed
        self.sites, self.works, self.bibliography = self._find_citations()

    # ---- finding citations

    def _old_footnotes(self) -> dict:
        if self._footnotes is None:
            return {}
        return {f.get(_q("id")): f for f in self._footnotes.findall("w:footnote", NS)
                if f.get(_q("type")) is None and f.get(_q("id")) not in ("-1", "0")}

    def _find_citations(self):
        """Every citation outside the bibliography, in the order a reader meets them."""
        root = self._document.getroot()
        paragraphs = _body_paragraphs(root)
        in_bibliography = _bibliography_paragraphs(paragraphs)
        old = self._old_footnotes()
        sites, works, bibliography, seen = [], {}, [], set()

        def add(fld, extra):
            items = []
            for it in _zotero_items(fld["instr"]):
                key = str(it["id"])
                works.setdefault(key, _source_details(it.get("itemData", {})))
                items.append({"work": key, "locator": it.get("locator"), "label": it.get("label"),
                              "prefix": it.get("prefix"), "suffix": it.get("suffix"),
                              # Cited for the first time in reading order: gets the full note, not the short one.
                              "first_time_cited": key not in seen})
                seen.add(key)
            site = {"id": f"c{len(sites) + 1:02d}", "printed": fld["result"], "_field": fld,
                    "items": [{k: v for k, v in i.items() if v is not None} for i in items]}
            site.update(extra)
            sites.append(site)
            return site

        for index, p in enumerate(paragraphs):
            if in_bibliography[index]:
                bibliography.append("".join(_run_text(r) for r in p.iter(_q("r"))))
                continue
            starts = {fld["runs"][0]: fld for fld in _top_level_fields(p) if _is_zotero_citation(fld)}
            runs = list(p.iter(_q("r")))
            for run in runs:
                if run in starts:
                    fld = starts[run]
                    before = "".join(_run_text(r) for r in runs[:runs.index(run)])
                    after = "".join(_run_text(r) for r in runs[runs.index(fld["runs"][-1]) + 1:])
                    add(fld, {"kind": "body", "_p": p, "text_before": before[-220:], "text_after": after[:50]})
                    continue
                ref = run.find("w:footnoteReference", NS)
                if ref is not None and ref.get(_q("id")) in old:
                    self._add_footnote_sites(old[ref.get(_q("id"))], ref.get(_q("id")), add)
        return sites, works, bibliography

    @staticmethod
    def _add_footnote_sites(footnote, footnote_id, add):
        """The citations inside one existing footnote, with the sentence around each."""
        for fp in footnote.findall("w:p", NS):
            fields = [f for f in _top_level_fields(fp) if _is_zotero_citation(f)]
            if not fields:
                continue
            inside = {r for f in _top_level_fields(fp) for r in f["runs"]}
            begins = {f["runs"][0]: f for f in fields}
            created, buf, marked = [], "", ""
            for r in fp.iter(_q("r")):
                if r in begins:
                    site = add(begins[r], {"kind": "footnote", "old_footnote": footnote_id, "_p": fp, "_before": buf})
                    if created:
                        created[-1]["_after"] = buf
                    created.append(site)
                    marked += f"⟦{site['id']}⟧"
                    buf = ""
                elif r not in inside and r.find("w:footnoteRef", NS) is None:
                    marked += _run_text(r)
                    buf += _run_text(r)
            if created:
                created[-1]["_after"] = buf
            for site in created:
                site["footnote_text"] = marked.strip()

    # ---- asking the model

    def prompt_for(self, sites: list, style: Optional[str] = None) -> str:
        """The request that asks the model for the footnotes for a group of citations.

        Args:
            sites: Some of ``self.sites``. A long article is sent in groups so
                   that no single reply is longer than a model will write.
            style: Which standard to write the footnotes in (a key of ``STYLES``);
                   ``None`` gives Chicago.

        Returns:
            The prompt text.
        """
        used = {i["work"] for s in sites for i in s["items"]}
        works = {k: v for k, v in self.works.items() if k in used}
        chosen = get_style(style)
        return PROMPT % {
            "style_name": chosen.full_name,
            "style_rules": chosen.rules,
            "works": json.dumps(works, ensure_ascii=False, indent=1),
            "bibliography": "\n".join(self.bibliography) or "(none)",
            "cites": json.dumps([_shown_to_model(s) for s in sites], ensure_ascii=False, indent=1),
        }

    # ---- making the changes

    def apply(self, edits: dict) -> Result:
        """Make the model's edits in the document.

        Args:
            edits: The model's replies, merged: ``{"notes": [...]}`` where each
                   entry is ``{"id", "note"}`` for a citation in the text or
                   ``{"id", "absorb", "text"}`` for one inside a footnote.

        Returns:
            What was done, and anything left alone.
        """
        chosen, problems = check_edits(edits, self.sites)
        result = Result(total=len(self.sites), problems=problems)
        if not chosen:
            return result
        footnotes = self._ensure_footnotes()
        existing = footnotes.findall("w:footnote", NS)
        template = self._footnote_template(existing)
        reference = self._reference_template()
        next_id = max([int(f.get(_q("id"))) for f in existing] + [0]) + 1
        old_fn = self._old_footnotes()
        before_text = {s["old_footnote"]: s["footnote_text"] for s in self.sites if s["kind"] == "footnote"}
        records = []
        for site in self.sites:
            edit = chosen.get(site["id"])
            if edit is None:
                continue
            if site["kind"] == "body":
                problem = _replace_with_footnote_mark(site, next_id, reference)
                if problem:
                    result.problems.append(problem)
                    continue
                _add_footnote(footnotes, template, next_id, edit["note"])
                records.append((site, edit, next_id))
                next_id += 1
            else:
                problem = _replace_inline(site, edit["text"], edit["absorb"])
                if problem:
                    result.problems.append(problem)
                    continue
                records.append((site, edit, None))
        self._describe(records, old_fn, before_text, result)
        return result

    def _describe(self, records, old_fn, before_text, result: Result) -> None:
        """Fill in the report: numbers are those Word will show, not the file's own."""
        order = [e.get(_q("id")) for e in self._document.getroot().iter(_q("footnoteReference"))]
        shown = {fid: n for n, fid in enumerate(order, 1)}
        seen_old = set()
        for site, edit, new_id in records:
            unsure = f" (the model was unsure: {edit.get('comment', '')})" if edit.get("uncertain") else ""
            if unsure:
                result.problems.append(f"{site['printed']} may need checking: the model was unsure. {edit.get('comment', '')}".strip())
            if site["kind"] == "body":
                result.new_footnotes += 1
                result.details.append(f"Footnote {shown[str(new_id)]}, from {site['printed']}{unsure}: {edit['note']}")
            else:
                result.inline += 1
                if site["old_footnote"] not in seen_old:
                    seen_old.add(site["old_footnote"])
                    fid = site["old_footnote"]
                    now = " ".join(_visible(p) for p in old_fn[fid].findall("w:p", NS))
                    result.details.append(f"Footnote {shown[fid]} (already there): {now}{unsure}")
        result.converted = len(records)
        for fid, fn in old_fn.items():
            text = " ".join(_visible(p) for p in fn.findall("w:p", NS))
            found = _AUTHOR_DATE.search(text)
            if fid in shown and found:
                result.problems.append(
                    f"Footnote {shown[fid]} still has a reference written in author-date form that is not a "
                    f"Zotero citation, so it was left as it is: …{found.group()}…"
                )

    def save(self, out) -> None:
        """Write the changed document to ``out`` (a new .docx; the original is untouched)."""
        parts = dict(self._parts)
        parts[DOCUMENT_PART] = _dump(self._document)
        if self._footnotes is not None:
            parts[FOOTNOTES_PART] = _dump(self._footnotes)
        names = self._order + [n for n in parts if n not in self._order]
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name in names:
                z.writestr(name, parts[name])

    # ---- footnote parts and templates

    def _ensure_footnotes(self):
        """The footnotes part, made (with the styles it needs) for a document that has none yet."""
        if self._footnotes is not None:
            return self._footnotes
        self._footnotes = etree.fromstring(
            f'<w:footnotes xmlns:w="{W}">'
            '<w:footnote w:type="separator" w:id="-1"><w:p><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>'
            '<w:r><w:separator/></w:r></w:p></w:footnote>'
            '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>'
            '<w:r><w:continuationSeparator/></w:r></w:p></w:footnote></w:footnotes>'.encode()
        )
        self._register_new_footnotes_part()
        self._ensure_footnote_styles()
        return self._footnotes

    def _register_new_footnotes_part(self) -> None:
        types = etree.fromstring(self._parts["[Content_Types].xml"])
        ct = "http://schemas.openxmlformats.org/package/2006/content-types"
        etree.SubElement(types, f"{{{ct}}}Override", PartName="/" + FOOTNOTES_PART, ContentType=_FOOTNOTES_TYPE)
        self._parts["[Content_Types].xml"] = _dump(types)
        rels_name = "word/_rels/document.xml.rels"
        rels = etree.fromstring(self._parts[rels_name])
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        used = {r.get("Id") for r in rels}
        n = 1
        while f"rId{n}" in used:
            n += 1
        etree.SubElement(rels, f"{{{rel_ns}}}Relationship", Id=f"rId{n}", Type=_FOOTNOTES_REL, Target="footnotes.xml")
        self._parts[rels_name] = _dump(rels)

    def _ensure_footnote_styles(self) -> None:
        if "word/styles.xml" not in self._parts:
            return
        styles = etree.fromstring(self._parts["word/styles.xml"])
        have = {(s.get(_q("type")), (s.find("w:name", NS).get(_q("val")) if s.find("w:name", NS) is not None else "").lower())
                for s in styles.findall("w:style", NS)}
        if ("paragraph", "footnote text") not in have:
            styles.append(etree.fromstring(
                f'<w:style xmlns:w="{W}" w:type="paragraph" w:styleId="FootnoteText"><w:name w:val="footnote text"/>'
                '<w:basedOn w:val="Normal"/><w:uiPriority w:val="99"/><w:unhideWhenUsed/>'
                '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>'
                '<w:rPr><w:sz w:val="20"/><w:szCs w:val="20"/></w:rPr></w:style>'))
        if ("character", "footnote reference") not in have:
            styles.append(etree.fromstring(
                f'<w:style xmlns:w="{W}" w:type="character" w:styleId="FootnoteReference"><w:name w:val="footnote reference"/>'
                '<w:uiPriority w:val="99"/><w:unhideWhenUsed/><w:rPr><w:vertAlign w:val="superscript"/></w:rPr></w:style>'))
        self._parts["word/styles.xml"] = _dump(styles)

    def _style_id(self, kind: str, name: str, fallback: str) -> str:
        if "word/styles.xml" not in self._parts:
            return fallback
        styles = etree.fromstring(self._parts["word/styles.xml"])
        for s in styles.findall("w:style", NS):
            n = s.find("w:name", NS)
            if s.get(_q("type")) == kind and n is not None and n.get(_q("val")).lower() == name:
                return s.get(_q("styleId"))
        return fallback

    def _footnote_template(self, existing):
        """A real footnote to copy the look of, or a plain one built from the document's footnote styles."""
        real = [f for f in existing if f.get(_q("type")) is None and f.find("w:p/w:r/w:footnoteRef", NS) is not None]
        if real:
            return real[0]
        text_style = self._style_id("paragraph", "footnote text", "FootnoteText")
        mark_style = self._style_id("character", "footnote reference", "FootnoteReference")
        return etree.fromstring(
            f'<w:footnote xmlns:w="{W}" w:id="1"><w:p><w:pPr><w:pStyle w:val="{text_style}"/></w:pPr>'
            f'<w:r><w:rPr><w:rStyle w:val="{mark_style}"/></w:rPr><w:footnoteRef/></w:r>'
            '<w:r><w:t xml:space="preserve"> </w:t></w:r><w:r><w:t>x</w:t></w:r></w:p></w:footnote>')

    def _reference_template(self):
        """A run that holds a footnote number, copied from the document if it has one."""
        found = self._document.getroot().find(".//w:r/w:footnoteReference/..", NS)
        if found is not None:
            return copy.deepcopy(found)
        mark_style = self._style_id("character", "footnote reference", "FootnoteReference")
        return etree.fromstring(
            f'<w:r xmlns:w="{W}"><w:rPr><w:rStyle w:val="{mark_style}"/></w:rPr><w:footnoteReference w:id="0"/></w:r>')


# ---------------------------------------------------------------- footnote styles

@dataclass(frozen=True)
class Style:
    """One citation standard the footnotes can be written in.

    Args:
        key: The short name used on the command line and in settings (``'chicago'``).
        label: What the person sees (``'Chicago'``).
        full_name: The standard as the model is told to follow it.
        rules: How this standard writes a full note and a short note, and the
               details that differ between standards, as instructions to the model.
    """

    key: str
    label: str
    full_name: str
    rules: str


STYLES: dict[str, Style] = {s.key: s for s in [
    Style(
        "chicago", "Chicago", "Chicago Manual of Style notes-and-bibliography style (17th edition)",
        """- An item with "first_time_cited": true gets a FULL citation: Firstname Lastname, Title (Place: Publisher, Year), page.
  Chapters: Firstname Lastname, "Chapter Title," in *Book Title*, ed. Firstname Lastname (Place: Publisher, Year), page.
  Articles: Firstname Lastname, "Article Title," *Journal* volume, no. issue (Year): page.
  An item with "first_time_cited": false gets a SHORT citation: Lastname, *Short Title*, page. (Chapters and articles keep
  the short title in quotation marks.) Use "title-short" when given; otherwise shorten to the first few key words.
  Do not use "Ibid."
- Page ranges take an en dash (43–44); Chicago abbreviates the second number as the printed citation does.""",
    ),
    Style(
        "mla", "MLA", "MLA Handbook (9th edition) footnote style",
        """- An item with "first_time_cited": true gets a FULL note in MLA's order, with commas and no parentheses:
  Firstname Lastname, *Title*, Publisher, Year, page.
  Chapters: Firstname Lastname, "Chapter Title," *Book Title*, edited by Firstname Lastname, Publisher, Year, page.
  Articles: Firstname Lastname, "Article Title," *Journal*, vol. volume, no. issue, Year, page.
  An item with "first_time_cited": false gets a SHORT note: Lastname, *Short Title*, page. (Chapters and articles keep
  the short title in quotation marks.) Use "title-short" when given. Do not use "Ibid." Leave out the place of publication.
- Page ranges are written with an en dash and both numbers in full (43–44).""",
    ),
    Style(
        "oscola", "OSCOLA", "OSCOLA (Oxford University Standard for the Citation of Legal Authorities, 4th edition) footnote style",
        """- An item with "first_time_cited": true gets a FULL note: Firstname Lastname, *Title* (Publisher Year) page.
  There is no place of publication and no comma before the page. Chapters: Firstname Lastname, 'Chapter Title' in
  Firstname Lastname (ed), *Book Title* (Publisher Year) page. Articles: Firstname Lastname, 'Article Title' (Year)
  volume *Journal* page.
  An item with "first_time_cited": false gets a SHORT note. OSCOLA refers back to the footnote holding the full
  citation, whose number you do not know, so write Lastname, *Short Title* page and set "uncertain" to true with
  the comment "needs cross-reference (n X)".
- Use SINGLE quotation marks around titles of chapters and articles. Page ranges use a hyphen (43-44), as OSCOLA does.""",
    ),
    Style(
        "sbl", "SBL", "Society of Biblical Literature (SBL Handbook of Style, 2nd edition) footnote style",
        """- An item with "first_time_cited": true gets a FULL note: Firstname Lastname, *Title* (Place: Publisher, Year), page.
  Chapters: Firstname Lastname, "Chapter Title," in *Book Title*, ed. Firstname Lastname (Place: Publisher, Year), page.
  Articles: Firstname Lastname, "Article Title," *Journal* volume (Year): page.
  An item with "first_time_cited": false gets a SHORT note: Lastname, *Short Title*, page. Use "title-short" when
  given. Do not use "Ibid."
- Page ranges take an en dash (43–44).""",
    ),
]}

DEFAULT_STYLE = "chicago"


def get_style(key: Optional[str]) -> Style:
    """The style called ``key`` (``None`` or blank gives the usual one).

    Raises:
        CitationError: If no such style exists; the message lists those that do.
    """
    key = (key or DEFAULT_STYLE).strip().lower()
    if key not in STYLES:
        raise CitationError(f"Unknown citation style '{key}'. Choose one of: {', '.join(STYLES)}.")
    return STYLES[key]


# ---------------------------------------------------------------- the request to the model

PROMPT = """You are preparing a scholarly article for print. Its in-text citations are in author-date form,
for example (Scheid 2006, 289). Each must become a citation in
%(style_name)s. Below are the citations, in reading order, the details of each source, and the
article's bibliography.

Each citation has a "kind":
- "body": it stands in the running text and becomes a FOOTNOTE. Return {"id", "note"}: the complete text of that footnote.
- "footnote": it already sits INSIDE an existing footnote, where it cannot become another footnote, so it becomes
  citation text INSIDE that sentence. "footnote_text" shows the whole footnote with a marker such as the id in
  angle brackets standing where the citation is. The printed citation (for example "(1996)" or "(Maeda 2003, 42)"; it
  may carry its own closing bracket) disappears and your text takes its place. Return {"id", "absorb", "text"}:
    * "absorb": words immediately before the marker that your text replaces, copied EXACTLY as they stand, such as the
      author's name that the citation completed ("Teeuwen ") or an opening bracket (" (") that the citation closes.
      Leave everything else alone, for example the "see" in "see Teeuwen". Use "" if nothing is to be replaced.
    * "text": what goes in place of the absorbed words and the printed citation. It is spliced into the sentence, so
      add any connecting words or punctuation it needs ("see Mark Teeuwen, ..."; "; see ..."). The footnote's own text
      after the marker is untouched and usually supplies the final period, so do NOT end "text" with a period unless
      nothing follows the marker.

Rules for the citation itself (both kinds):
%(style_rules)s
- A citation may hold several sources; give them in one note or one text, separated by semicolons, in the order given.
  A printed citation such as "(Maeda 2002, 2003)" or "(Grapard 1992a, 1992b)" lists works with no page: cite each work.
- Use "locator" for the page number or "chap." and so on. If the printed citation shows words such as "see" or a
  remark, keep their meaning in the note.
- Japanese, Chinese and Korean authors and editors keep their family name FIRST, as the bibliography writes them,
  with no comma and no reordering: "Inoue Tomokatsu", "Ito Satoshi", never "Tomokatsu Inoue". Their short citations use the
  family name alone ("Inoue, *Kinsei no jinja*, 34."). Western authors are written Firstname Lastname as usual. The
  source details list "family" and "given" parts; decide the order from the bibliography, not from those labels.
- A short title is the first few words of the MAIN title, before any colon, unless "title-short" is given.
- Use only what the source details and bibliography say. Never invent a publisher, place, year or page. If something
  needed is missing, give the best you can and set "uncertain" to true with a short "comment" (otherwise omit both).
- Keep non-English titles exactly as the bibliography writes them, including diacritics. Put a bracketed translation
  AFTER the italic title, not inside the italics, and keep volume numbers outside the italics too.
- Mark italics with single asterisks, like *Title*. Use no other markup. Typographic (curly) quotation marks, except where the style above says otherwise.
- A "body" note ends with a period.
- If something is not a citation to a source, set "skip" to true and leave the rest empty.

Reply with JSON only, in this shape:
{"notes": [{"id": "c01", "note": "..."}, {"id": "c02", "absorb": "Teeuwen ", "text": "..."}]}

SOURCES (keyed by the "work" number in each citation):
%(works)s

BIBLIOGRAPHY:
%(bibliography)s

CITATIONS:
%(cites)s
"""


def _shown_to_model(site: dict) -> dict:
    out = {k: v for k, v in site.items() if not k.startswith("_") and k != "footnote_text"}
    if site["kind"] == "footnote":
        out["footnote_text"] = site["footnote_text"]
        out["text_before_marker"] = site["_before"][-90:]
        out["text_after_marker"] = site["_after"][:40]
    return out


def parse_reply(text: str) -> dict:
    """The model's reply as data: the first JSON object in the text.

    Raises:
        ValueError: If the reply holds no JSON object.
    """
    start = text.find("{")
    if start < 0:
        raise ValueError("The model's reply held no list of footnotes.")
    data, _ = json.JSONDecoder().raw_decode(text[start:])
    return data


# ---------------------------------------------------------------- checking the model's edits

def tidy_note(note: str) -> str:
    """Fix italics slips: a bracketed translation or a volume number belongs outside the italic title."""
    note = re.sub(r"\*([^*]+?) (\[[^\]]+\])((?:, [^*]*)?)\*", r"*\1* \2\3", note)
    note = re.sub(r"\*([^*]+?), (\d+)\*", r"*\1*, \2", note)
    return note.strip()


def check_edits(edits: dict, sites: list):
    """Keep only edits that name a real citation once and make sense.

    Returns:
        ``(chosen, problems)``: the usable edits by citation id, and a plain
        sentence about each citation that is being left as it was.
    """
    by_id = {s["id"]: s for s in sites}
    chosen, problems = {}, []
    for e in edits.get("notes", []):
        s = by_id.get(e.get("id"))
        if s is None:
            problems.append(f"The model named a citation that is not in the document ({e.get('id')!r}); ignored.")
        elif e["id"] in chosen:
            problems.append(f"The model answered {s['printed']} twice; the first answer was used.")
        elif e.get("skip"):
            problems.append(f"{s['printed']} was left as it is: the model said it is not a citation. {e.get('comment', '')}".strip())
            chosen.setdefault(e["id"], None)
        elif s["kind"] == "body":
            if not (e.get("note") or "").strip():
                problems.append(f"{s['printed']} was left as it is: the model gave no footnote for it.")
            else:
                e["note"] = tidy_note(e["note"])
                chosen[e["id"]] = e
        else:
            text, absorb = tidy_note(e.get("text") or ""), e.get("absorb") or ""
            if not text:
                problems.append(f"{s['printed']} was left as it is: the model gave no text for it.")
            elif not s["_before"].endswith(absorb) or len(absorb) > 120:
                problems.append(f"{s['printed']} was left as it is: the words the model meant to replace "
                                f"({absorb!r}) are not what stands before it.")
            else:
                if text.endswith(".") and s["_after"].lstrip()[:1] in (".", ";", ",", ":"):
                    text = text[:-1]
                # Taking words away must not glue the new text onto the word before it.
                kept = s["_before"][:len(s["_before"]) - len(absorb)]
                if kept and (kept[-1].isalnum() or kept[-1] in ".,;:”’)") and (text[0].isalnum() or text[0] in "(“‘"):
                    text = " " + text
                e["text"], e["absorb"] = text, absorb
                chosen[e["id"]] = e
    for site in sites:
        if site["id"] not in chosen and not any(site["printed"] in p for p in problems):
            problems.append(f"{site['printed']} was left as it is: the model gave nothing for it.")
    return {k: v for k, v in chosen.items() if v is not None}, problems


# ---------------------------------------------------------------- changing the document

_SAFE_FIELD_CONTENT = {"rPr", "fldChar", "instrText", "t", "lastRenderedPageBreak"}
_AUTHOR_DATE = re.compile(
    r"\b[A-ZĀ-ſ][\w’'-]+(?: and [A-ZĀ-ſ][\w’'-]+| et al\.)? \(?(?:1[5-9]|20)\d\d[a-z]?\b(?![–-]\d{3,4}\))"
)


def _dump(tree) -> bytes:
    return etree.tostring(tree, xml_declaration=True, encoding="UTF-8", standalone=True)


def _only_text(run):
    """The run's one text element, if the run holds nothing else."""
    kids = [k for k in run if k.tag != _q("rPr")]
    return kids[0] if len(kids) == 1 and kids[0].tag == _q("t") else None


def _set_text(t, text: str) -> None:
    t.text = text
    t.set(f"{{{XML}}}space", "preserve")


def _next_run(el):
    """The run after this element, stepping over spelling-check markers."""
    nxt = el.getnext()
    while nxt is not None and nxt.tag in (_q("proofErr"), _q("bookmarkStart"), _q("bookmarkEnd")):
        nxt = nxt.getnext()
    return nxt if nxt is not None and nxt.tag == _q("r") else None


def _italic_pieces(note: str):
    """Split 'Title, *Book*, 4.' into (text, italic) pieces."""
    return [(piece, i % 2 == 1) for i, piece in enumerate(re.split(r"\*", note)) if piece]


def _styled_run(rpr_template, text: str, italic: bool):
    r = etree.Element(_q("r"))
    rpr = copy.deepcopy(rpr_template) if rpr_template is not None else etree.Element(_q("rPr"))
    for tag in ("i", "iCs", "b", "bCs", "vertAlign"):
        for e in rpr.findall(f"w:{tag}", NS):
            rpr.remove(e)
    if italic:
        after = rpr.find("w:rFonts", NS)
        els = etree.Element(_q("i")), etree.Element(_q("iCs"))
        for el in reversed(els):
            (after.addnext(el) if after is not None else rpr.insert(0, el))
    r.append(rpr)
    _set_text(etree.SubElement(r, _q("t")), text)
    return r


def _add_footnote(footnotes_root, template, number: int, note: str) -> None:
    """A new footnote with the look of the document's own."""
    fn = etree.SubElement(footnotes_root, _q("footnote"))
    fn.set(_q("id"), str(number))
    src_p = template.find("w:p", NS)
    p = etree.SubElement(fn, _q("p"))
    ppr = src_p.find("w:pPr", NS)
    if ppr is not None:
        p.append(copy.deepcopy(ppr))
    number_run = src_p.find(".//w:r/w:footnoteRef/..", NS)  # the footnote's own number
    p.append(copy.deepcopy(number_run))
    text_run = next((r for r in src_p.iter(_q("r")) if r.find("w:t", NS) is not None), number_run)
    text_rpr = text_run.find("w:rPr", NS)
    p.append(_styled_run(text_rpr, " ", False))
    for piece, italic in _italic_pieces(note):
        p.append(_styled_run(text_rpr, piece, italic))


def _remove_field(fld) -> None:
    for run in fld["runs"]:
        parent = run.getparent()
        parent.remove(run)
        if parent.tag in (_q("ins"), _q("del")) and len(parent) == 0:
            parent.getparent().remove(parent)


def _unusual_content(fld):
    """Anything inside a citation field that isn't plain field machinery or words (a picture, a comment mark)."""
    for run in fld["runs"]:
        odd = {c.tag.split("}")[1] for c in run} - _SAFE_FIELD_CONTENT
        if odd:
            return sorted(odd)
    return None


def _replace_with_footnote_mark(site, number: int, reference_template) -> Optional[str]:
    """Take a citation field out of the running text and put a footnote number where it stood."""
    fld, p = site["_field"], site["_p"]
    if _unusual_content(fld):
        return f"{site['printed']} was left as it is: it has something in it, such as a picture or a comment mark, that would be lost."
    first, last = fld["runs"][0], fld["runs"][-1]
    ref = copy.deepcopy(reference_template)
    ref.find("w:footnoteReference", NS).set(_q("id"), str(number))

    # The number goes after any punctuation that follows the citation.
    anchor, after_run = None, _next_run(last)
    if after_run is not None:
        t = _only_text(after_run)
        m = re.match(r"^[.,;:?!”’\"]+", t.text or "") if t is not None else None
        if m and t is not None:
            if m.end() < len(t.text or ""):
                tail = copy.deepcopy(after_run)
                _set_text(_only_text(tail), (t.text or "")[m.end():])
                _set_text(t, m.group())
                after_run.addnext(tail)
            anchor = after_run
    # The space before the opening bracket goes, so the number sits against the word.
    previous = None
    for r in p.iter(_q("r")):
        if r is first:
            break
        if r.find("w:t", NS) is not None:
            previous = r
    if previous is not None:
        pt = previous.findall("w:t", NS)[-1]
        if pt.text and pt.text != pt.text.rstrip():
            _set_text(pt, pt.text.rstrip())
    (anchor if anchor is not None else last).addnext(ref)
    _remove_field(fld)
    return None


def _replace_inline(site, text: str, absorb: str) -> Optional[str]:
    """Replace a citation field inside an existing footnote with plain citation text."""
    fld, p = site["_field"], site["_p"]
    if _unusual_content(fld):
        return f"{site['printed']} was left as it is: it has something in it, such as a picture or a comment mark, that would be lost."
    first = fld["runs"][0]
    proto = next((r for r in fld["runs"] if r.find("w:t", NS) is not None), first)
    rpr = proto.find("w:rPr", NS)
    inside = {r for f in _top_level_fields(p) for r in f["runs"]}
    if absorb:
        remaining = len(absorb)
        runs = list(p.iter(_q("r")))
        for r in reversed(runs[:runs.index(first)]):
            if remaining == 0 or r in inside or r.find("w:footnoteRef", NS) is not None:
                break
            for t in reversed(r.findall("w:t", NS)):
                have = t.text or ""
                if len(have) <= remaining:
                    remaining -= len(have)
                    t.text = ""
                else:
                    _set_text(t, have[:-remaining])
                    remaining = 0
                    break
            only = _only_text(r)
            if only is not None and not (only.text or ""):
                r.getparent().remove(r)
    # A period or comma that follows a closing quotation mark belongs inside it (American style).
    following = _next_run(fld["runs"][-1])
    t = _only_text(following) if following is not None else None
    if t is not None and text.endswith(("”", "’")) and (t.text or "")[:1] in (".", ","):
        text = text[:-1] + t.text[0] + text[-1]
        _set_text(t, t.text[1:])
    for piece, italic in _italic_pieces(text):
        first.addprevious(_styled_run(rpr, piece, italic))
    _remove_field(fld)
    return None


def _visible(p) -> str:
    return "".join(t.text or "" for t in p.iter(_q("t"))).strip()
