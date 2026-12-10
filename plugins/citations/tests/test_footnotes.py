"""Tests for plugins/webui/src/footnotes.py — turning Zotero citations in a Word file into footnotes.

No model is involved: each test hands the module the footnotes a model might
have written and looks at what happened to the document. The Word files are
built by hand in helpers.py, so each says exactly what is in it.
"""

import sys
import zipfile

import pytest

from plugins.citations.tests.helpers import (
    citation_docx, footnote, footnote_reference, paragraph, run, work, zotero_bibliography, zotero_citation,
)

footnotes = sys.modules["_pu_citations_footnotes"]

SCHEID = work(1, "Scheid", "Secrets", "2006")
TEEUWEN = work(2, "Teeuwen", "Ise", "1996")
BARDY = work(3, "Bardy", "Priests", "2021")


def _text_of(path, part):
    """A part of the .docx with its markup taken out, footnote numbers shown as [^id]."""
    from lxml import etree

    with zipfile.ZipFile(path) as z:
        root = etree.fromstring(z.read(part))
    out = []
    for p in root.iter(f"{{{footnotes.W}}}p"):
        pieces = []
        for el in p.iter():
            if el.tag == f"{{{footnotes.W}}}t":
                pieces.append(el.text or "")
            elif el.tag == f"{{{footnotes.W}}}footnoteReference":
                pieces.append(f"[^{el.get(f'{{{footnotes.W}}}id')}]")
        out.append("".join(pieces))
    return out


@pytest.fixture
def no_footnotes_yet(tmp_path):
    """Two citations of the same book in the text, a bibliography, and no footnotes part at all."""
    body = (
        paragraph(run("The code is secret "), zotero_citation("(Scheid 2006, 289)", (SCHEID, "289")), run(". Next sentence."))
        + paragraph(run("Again "), zotero_citation("(Scheid 2006, 290)", (SCHEID, "290")), run("."))
        + zotero_bibliography("Scheid, Ann. 2006. Secrets. Leiden: Press.", "Teeuwen, Ann. 1996. Ise. Leiden: Press.")
    )
    return citation_docx(tmp_path / "plain.docx", body)


@pytest.fixture
def with_a_footnote(tmp_path):
    """A footnote that already cites a book, and a later citation of the same book in the text."""
    body = (
        paragraph(run("Early work"), footnote_reference(1), run("."))
        + paragraph(run("Later claim "), zotero_citation("(Teeuwen 1996, 99)", (TEEUWEN, "99")), run("."))
    )
    notes = footnote(1, run("On Ise, see Teeuwen "), zotero_citation("(1996)", (TEEUWEN, None)), run("; also elsewhere."))
    return citation_docx(tmp_path / "noted.docx", body, notes)


class TestFindingCitations:
    def test_counts_citations_in_the_text_and_inside_footnotes(self, with_a_footnote):
        assert footnotes.count_citations(with_a_footnote) == 2

    def test_the_bibliography_is_not_a_citation(self, no_footnotes_yet):
        doc = footnotes.CitationDocument(no_footnotes_yet)
        assert [s["printed"] for s in doc.sites] == ["(Scheid 2006, 289)", "(Scheid 2006, 290)"]
        assert doc.bibliography == ["Scheid, Ann. 2006. Secrets. Leiden: Press.", "Teeuwen, Ann. 1996. Ise. Leiden: Press."]

    def test_a_file_that_is_not_a_word_document_counts_as_none(self, tmp_path):
        text = tmp_path / "notes.docx"
        text.write_text("not a zip file")
        assert footnotes.count_citations(text) == 0
        with pytest.raises(footnotes.CitationError, match="could not be read"):
            footnotes.CitationDocument(text)

    def test_a_document_with_no_zotero_citations_counts_as_none(self, tmp_path):
        path = citation_docx(tmp_path / "bare.docx", paragraph(run("Just words (Scheid 2006, 289).")))
        assert footnotes.count_citations(path) == 0

    def test_first_citation_is_decided_in_reading_order_across_footnotes_and_text(self, with_a_footnote):
        doc = footnotes.CitationDocument(with_a_footnote)
        inside, in_text = doc.sites
        assert (inside["kind"], in_text["kind"]) == ("footnote", "body")
        assert inside["items"][0]["first_time_cited"] is True
        assert in_text["items"][0]["first_time_cited"] is False

    def test_a_footnote_citation_carries_the_sentence_around_it(self, with_a_footnote):
        inside = footnotes.CitationDocument(with_a_footnote).sites[0]
        assert inside["footnote_text"] == "On Ise, see Teeuwen ⟦c01⟧; also elsewhere."
        assert inside["_before"].strip() == "On Ise, see Teeuwen"
        assert inside["_before"].endswith("Teeuwen ")
        assert inside["_after"].startswith("; also")

    def test_the_request_names_only_the_sources_a_group_uses(self, with_a_footnote):
        doc = footnotes.CitationDocument(with_a_footnote)
        doc.works["99"] = {"title": "Not cited here"}
        prompt = doc.prompt_for(doc.sites)
        assert "Ise" in prompt and "Not cited here" not in prompt
        assert '"first_time_cited": false' in prompt


class TestTurningCitationsIntoFootnotes:
    NOTES = {"notes": [
        {"id": "c01", "note": "Ann Scheid, *Secrets* (Leiden: Press, 2006), 289."},
        {"id": "c02", "note": "Scheid, *Secrets*, 290."},
    ]}

    def _converted(self, source, tmp_path, edits):
        doc = footnotes.CitationDocument(source)
        result = doc.apply(edits)
        out = tmp_path / "out.docx"
        doc.save(out)
        return result, out

    def test_each_citation_becomes_a_footnote_after_the_punctuation(self, no_footnotes_yet, tmp_path):
        result, out = self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        assert (result.converted, result.total, result.new_footnotes, result.inline) == (2, 2, 2, 0)
        body = _text_of(out, "word/document.xml")
        assert body[0] == "The code is secret.[^1] Next sentence."
        assert body[1] == "Again.[^2]"
        notes = _text_of(out, "word/footnotes.xml")
        assert any(n.strip() == "Ann Scheid, Secrets (Leiden: Press, 2006), 289." for n in notes)

    def test_the_zotero_field_is_removed_with_the_words(self, no_footnotes_yet, tmp_path):
        _result, out = self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        with zipfile.ZipFile(out) as z:
            assert "ZOTERO_ITEM" not in z.read("word/document.xml").decode()

    def test_italic_titles_are_italic_in_the_footnote(self, no_footnotes_yet, tmp_path):
        _result, out = self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        with zipfile.ZipFile(out) as z:
            assert "<w:i/>" in z.read("word/footnotes.xml").decode()

    def test_a_document_with_no_footnotes_gets_the_part_the_styles_and_the_links_it_needs(self, no_footnotes_yet, tmp_path):
        _result, out = self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            assert "word/footnotes.xml" in names
            assert "/word/footnotes.xml" in z.read("[Content_Types].xml").decode()
            assert "relationships/footnotes" in z.read("word/_rels/document.xml.rels").decode()
            styles = z.read("word/styles.xml").decode()
            assert 'w:styleId="FootnoteText"' in styles and 'w:styleId="FootnoteReference"' in styles
            assert 'w:type="separator"' in z.read("word/footnotes.xml").decode()

    def test_the_new_file_opens_as_a_word_document(self, no_footnotes_yet, tmp_path):
        import docx

        _result, out = self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        assert docx.Document(str(out)).paragraphs[0].text.startswith("The code is secret")

    def test_the_original_file_is_untouched(self, no_footnotes_yet, tmp_path):
        before = open(no_footnotes_yet, "rb").read()
        self._converted(no_footnotes_yet, tmp_path, self.NOTES)
        assert open(no_footnotes_yet, "rb").read() == before

    def test_a_citation_inside_a_footnote_becomes_text_in_that_sentence(self, with_a_footnote, tmp_path):
        edits = {"notes": [
            {"id": "c01", "absorb": "Teeuwen ", "text": "Ann Teeuwen, *Ise* (Leiden: Press, 1996)"},
            {"id": "c02", "note": "Teeuwen, *Ise*, 99."},
        ]}
        result, out = self._converted(with_a_footnote, tmp_path, edits)
        assert (result.new_footnotes, result.inline) == (1, 1)
        notes = _text_of(out, "word/footnotes.xml")
        assert "On Ise, see Ann Teeuwen, Ise (Leiden: Press, 1996); also elsewhere." in [n.strip() for n in notes]
        with zipfile.ZipFile(out) as z:
            assert "ZOTERO" not in z.read("word/footnotes.xml").decode()

    def test_new_footnotes_take_the_look_of_the_documents_own(self, with_a_footnote, tmp_path):
        edits = {"notes": [
            {"id": "c01", "absorb": "Teeuwen ", "text": "Ann Teeuwen, *Ise*"},
            {"id": "c02", "note": "Teeuwen, *Ise*, 99."},
        ]}
        _result, out = self._converted(with_a_footnote, tmp_path, edits)
        with zipfile.ZipFile(out) as z:
            assert z.read("word/footnotes.xml").decode().count('<w:pStyle w:val="FootnoteText"/>') == 2

    def test_footnote_numbers_in_the_report_are_the_ones_word_shows(self, with_a_footnote, tmp_path):
        edits = {"notes": [
            {"id": "c01", "absorb": "Teeuwen ", "text": "Ann Teeuwen, *Ise*"},
            {"id": "c02", "note": "Teeuwen, *Ise*, 99."},
        ]}
        result, _out = self._converted(with_a_footnote, tmp_path, edits)
        assert result.details[0].startswith("Footnote 1 (already there)")
        assert result.details[1].startswith("Footnote 2, from (Teeuwen 1996, 99)")

    def test_a_full_stop_that_follows_a_closing_quotation_mark_moves_inside_it(self, tmp_path):
        notes = footnote(1, run("See "), zotero_citation("(Bardy 2021)", (BARDY, None)), run("."))
        path = citation_docx(tmp_path / "q.docx", paragraph(run("Claim"), footnote_reference(1), run(".")), notes)
        edits = {"notes": [{"id": "c01", "absorb": "", "text": "Ann Bardy, “Priests”"}]}
        _result, out = self._converted(path, tmp_path, edits)
        assert "See Ann Bardy, “Priests.”" in [n.strip() for n in _text_of(out, "word/footnotes.xml")]

    def test_words_taken_away_do_not_glue_the_new_text_to_the_word_before(self, tmp_path):
        notes = footnote(1, run("appears in Journal ("), zotero_citation("Bardy 2021)", (BARDY, None)), run("."))
        path = citation_docx(tmp_path / "g.docx", paragraph(run("Claim"), footnote_reference(1), run(".")), notes)
        edits = {"notes": [{"id": "c01", "absorb": " (", "text": "(Ann Bardy, *Priests*)"}]}
        _result, out = self._converted(path, tmp_path, edits)
        assert "appears in Journal (Ann Bardy, Priests)." in [n.strip() for n in _text_of(out, "word/footnotes.xml")]

    def test_a_citation_with_a_comment_mark_inside_is_left_alone(self, tmp_path):
        field = zotero_citation("(Scheid 2006, 289)", (SCHEID, "289")).replace(
            '<w:fldChar w:fldCharType="separate"/></w:r>',
            '<w:fldChar w:fldCharType="separate"/></w:r><w:r><w:commentReference w:id="0"/></w:r>',
        )
        path = citation_docx(tmp_path / "c.docx", paragraph(run("Claim "), field, run(".")))
        doc = footnotes.CitationDocument(path)
        result = doc.apply({"notes": [{"id": "c01", "note": "Scheid, *Secrets*, 289."}]})
        assert result.converted == 0
        assert any("picture or a comment mark" in p for p in result.problems)

    def test_the_model_saying_it_was_unsure_is_reported(self, no_footnotes_yet):
        doc = footnotes.CitationDocument(no_footnotes_yet)
        edits = {"notes": [
            {"id": "c01", "note": "Ann Scheid, *Secrets* (2006), 289.", "uncertain": True, "comment": "No publisher given."},
            {"id": "c02", "note": "Scheid, *Secrets*, 290."},
        ]}
        result = doc.apply(edits)
        assert result.converted == 2
        assert any("No publisher given." in p for p in result.problems)

    def test_author_date_text_that_is_not_a_zotero_citation_is_pointed_out(self, tmp_path):
        notes = footnote(1, run("See Scheid (2001) on this; Hattori (1757–1824) said otherwise."),
                         zotero_citation("(Teeuwen 1996, 99)", (TEEUWEN, "99")))
        path = citation_docx(tmp_path / "p.docx", paragraph(run("Claim"), footnote_reference(1), run(".")), notes)
        result = footnotes.CitationDocument(path).apply({"notes": [{"id": "c01", "absorb": "", "text": "Ann Teeuwen, *Ise*"}]})
        warned = " ".join(result.problems)
        assert "Scheid (2001" in warned
        assert "Hattori" not in warned  # a pair of life dates is not a reference


class TestCheckingWhatTheModelSaid:
    def _sites(self, path):
        return footnotes.CitationDocument(path).sites

    def test_unknown_duplicate_empty_and_skipped_answers_are_set_aside_with_a_reason(self, no_footnotes_yet):
        sites = self._sites(no_footnotes_yet)
        edits = {"notes": [
            {"id": "c01", "note": "Scheid, *Secrets*, 289."},
            {"id": "c01", "note": "A second answer."},
            {"id": "c99", "note": "Nobody asked."},
            {"id": "c02", "skip": True, "comment": "Not a citation."},
        ]}
        chosen, problems = footnotes.check_edits(edits, sites)
        assert list(chosen) == ["c01"]
        assert chosen["c01"]["note"] == "Scheid, *Secrets*, 289."
        text = " ".join(problems)
        assert "twice" in text and "c99" in text and "not a citation" in text

    def test_a_citation_the_model_never_mentioned_is_left_as_it_was(self, no_footnotes_yet):
        _chosen, problems = footnotes.check_edits({"notes": []}, self._sites(no_footnotes_yet))
        assert len(problems) == 2 and all("left as it is" in p for p in problems)

    def test_words_to_replace_that_are_not_there_leave_the_citation_alone(self, with_a_footnote):
        sites = self._sites(with_a_footnote)
        edits = {"notes": [{"id": "c01", "absorb": "Wrong ", "text": "x"}, {"id": "c02", "note": "Teeuwen, *Ise*, 99."}]}
        chosen, problems = footnotes.check_edits(edits, sites)
        assert list(chosen) == ["c02"]
        assert any("not what stands before it" in p for p in problems)

    def test_a_final_full_stop_is_dropped_when_the_sentence_supplies_one(self, with_a_footnote):
        sites = self._sites(with_a_footnote)
        chosen, _ = footnotes.check_edits({"notes": [{"id": "c01", "absorb": "Teeuwen ", "text": "Ann Teeuwen, *Ise*."}]}, sites)
        assert chosen["c01"]["text"] == "Ann Teeuwen, *Ise*"


class TestTidyingNotes:
    @pytest.mark.parametrize(("given", "expected"), [
        ("*Kinsei [Early modern shrines]* (Tokyo, 2007), 34.", "*Kinsei* [Early modern shrines] (Tokyo, 2007), 34."),
        ("*Urabe shinto, 1* (Tokyo, 1985), 13.", "*Urabe shinto*, 1 (Tokyo, 1985), 13."),
        ("*Title* (Place: Press, 2000), 4.", "*Title* (Place: Press, 2000), 4."),
    ])
    def test_translations_and_volume_numbers_leave_the_italics(self, given, expected):
        assert footnotes.tidy_note(given) == expected


class TestReadingTheReply:
    def test_the_list_is_found_among_other_words(self):
        reply = 'Here you are:\n```json\n{"notes": [{"id": "c01", "note": "x."}]}\n```'
        assert footnotes.parse_reply(reply) == {"notes": [{"id": "c01", "note": "x."}]}

    def test_a_reply_with_no_list_is_an_error(self):
        with pytest.raises(ValueError, match="no list of footnotes"):
            footnotes.parse_reply("I could not do that.")
