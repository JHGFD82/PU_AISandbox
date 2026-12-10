"""Tests for plugins/citations/plugin.py: the command, the web interface's job, and what it offers beside an attached file.

The model is replaced by one that answers from the citations it is shown, so
these tests are about the plugin's own work (the file in, the file out, the
groups, the cost), not about what a model would write.
"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import pytest

from plugins.citations.plugin import ACTION_ID, CitationsPlugin, plugin
from plugins.citations.tests.helpers import citation_docx, paragraph, run, work, zotero_citation
from src.errors import CLIError
from src.runtime.ui_action import UiAttachmentOffer

BOOK = work(1, "Scheid", "Secrets", "2006")


@pytest.fixture
def word_file(tmp_path):
    body = paragraph(run("First claim "), zotero_citation("(Scheid 2006, 289)", (BOOK, "289")), run("."))
    body += paragraph(run("Second claim "), zotero_citation("(Scheid 2006, 290)", (BOOK, "290")), run("."))
    return citation_docx(tmp_path / "essay.docx", body)


@pytest.fixture
def model_prompts(monkeypatch):
    """Stands in for SandboxProcessor with a model that writes a note per citation; returns the prompts it was sent."""
    class _Prompts(list):
        sandboxes: list

    prompts = _Prompts()
    prompts.sandboxes = []

    class _Service:
        def write_footnotes(self, prompt):
            prompts.append(prompt)
            notes = [{"id": i, "note": f"Note for {i}."} for i in ("c01", "c02") if f'"id": "{i}"' in prompt]
            return {"content": json.dumps({"notes": notes}), "model": "m",
                    "prompt_tokens": 1000, "completion_tokens": 100, "cost": 0.01}

    class _Sandbox:
        def __init__(self, professor, model=None, **settings):
            self.professor, self.model, self.settings = professor, model, settings
            self.citation_service = _Service()
            prompts.sandboxes.append(self)

    monkeypatch.setattr("src.runtime.sandbox_processor.SandboxProcessor", _Sandbox)
    return prompts


class TestIdentity:
    def test_the_command_and_its_model_role(self):
        assert plugin.commands == ["citations"]
        assert "citations" in plugin.model_roles

    def test_the_job_is_declared_for_the_web_interface(self):
        assert plugin.ui_action.id == ACTION_ID
        assert [f.kind for f in plugin.ui_action.fields] == ["file", "select"]
        style_field = plugin.ui_action.fields[1]
        assert [c["value"] for c in style_field.choices] == ["chicago", "mla", "oscola", "sbl"]

    def test_the_command_takes_a_document_and_the_usual_flags(self):
        parser = argparse.ArgumentParser()
        plugin.register_subparsers(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["citations", "-i", "essay.docx", "-o", "out.docx", "-m", "gpt-4o"])
        assert (args.input_file, args.output_file, args.model) == ("essay.docx", "out.docx", "gpt-4o")
        with pytest.raises(SystemExit):
            parser.parse_args(["citations"])


class TestOfferingToTheAttachButton:
    def test_a_word_file_with_citations_gets_one_offer_for_its_own_job(self, word_file):
        offers = plugin.attachment_offers("essay.docx", word_file)
        assert len(offers) == 1 and isinstance(offers[0], UiAttachmentOffer)
        assert offers[0].action_id == plugin.ui_action.id
        assert offers[0].label == "Turn the 2 citations into Chicago footnotes"
        assert "not changed" in offers[0].warning

    def test_one_citation_reads_in_the_singular(self, tmp_path):
        path = citation_docx(tmp_path / "one.docx", paragraph(zotero_citation("(Scheid 2006, 1)", (BOOK, "1"))))
        assert plugin.attachment_offers("one.docx", path)[0].label == "Turn the citation into a Chicago footnote"

    @pytest.mark.parametrize("name", ["notes.txt", "scan.pdf", "old.doc"])
    def test_other_kinds_of_file_get_nothing(self, name, word_file):
        assert plugin.attachment_offers(name, word_file) == []

    def test_a_word_file_without_citations_gets_nothing(self, tmp_path):
        path = citation_docx(tmp_path / "bare.docx", paragraph(run("Just words (Scheid 2006, 289).")))
        assert plugin.attachment_offers("bare.docx", path) == []


class TestTheWebInterfaceJob:
    def _job(self, word_file, tmp_path, **kw):
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        progress = []
        result = plugin.run_ui_action(
            {"file_path": str(word_file), "file_name": "essay.docx"}, "heller", kw.get("model"),
            lambda done, total: progress.append((done, total)), str(out),
        )
        return result, progress

    def test_a_word_file_goes_in_and_one_with_footnotes_comes_back(self, word_file, model_prompts, tmp_path):
        result, _ = self._job(word_file, tmp_path)
        assert result.output_filename == "essay (Chicago footnotes).docx"
        assert "Turned 2 of 2 citations" in result.summary
        with zipfile.ZipFile(result.output_path) as z:
            notes = z.read("word/footnotes.xml").decode()
            assert "Note for c01." in notes and "Note for c02." in notes
            assert "ZOTERO_ITEM" not in z.read("word/document.xml").decode()

    def test_the_cost_of_the_models_work_is_reported(self, word_file, model_prompts, tmp_path):
        result, _ = self._job(word_file, tmp_path)
        assert (result.prompt_tokens, result.completion_tokens, result.cost) == (1000, 100, 0.01)

    def test_the_chosen_model_and_professor_are_used(self, word_file, model_prompts, tmp_path):
        self._job(word_file, tmp_path, model="gpt-4o")
        assert (model_prompts.sandboxes[-1].professor, model_prompts.sandboxes[-1].model) == ("heller", "gpt-4o")

    def test_a_long_document_goes_in_groups_and_each_group_is_counted(self, word_file, model_prompts, tmp_path, monkeypatch):
        import plugins.citations.plugin as module

        monkeypatch.setattr(module, "_CITATIONS_PER_REQUEST", 1)
        result, progress = self._job(word_file, tmp_path)
        assert len(model_prompts) == 2
        assert progress == [(1, 2), (2, 2)]
        assert result.cost == pytest.approx(0.02)

    def test_a_document_with_no_zotero_citations_says_so(self, tmp_path):
        path = citation_docx(tmp_path / "plain.docx", paragraph(run("Nothing cited (Scheid 2006, 289).")))
        with pytest.raises(CLIError, match="no Zotero citations"):
            plugin.run_ui_action({"file_path": path, "file_name": "plain.docx"}, "heller", None, None, str(tmp_path))

    def test_an_old_doc_file_is_refused_with_advice(self, tmp_path):
        old = tmp_path / "old.doc"
        old.write_bytes(b"not really a document")
        with pytest.raises(CLIError, match="Older .doc files need to be saved as .docx first"):
            plugin.run_ui_action({"file_path": str(old), "file_name": "old.doc"}, "heller", None, None, str(tmp_path))

    def test_a_file_that_is_not_really_a_word_document_is_refused(self, tmp_path):
        bad = tmp_path / "bad.docx"
        bad.write_bytes(b"not a zip")
        with pytest.raises(CLIError, match="could not be read as a Word document"):
            plugin.run_ui_action({"file_path": str(bad), "file_name": "bad.docx"}, "heller", None, None, str(tmp_path))

    def test_a_reply_that_cannot_be_read_is_asked_for_once_more_then_reported(self, word_file, monkeypatch, tmp_path):
        calls = []

        class _Service:
            def write_footnotes(self, prompt):
                calls.append(prompt)
                return {"content": "Sorry, I can't.", "model": "m", "prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}

        class _Sandbox:
            def __init__(self, *_a, **_k):
                self.citation_service = _Service()

        monkeypatch.setattr("src.runtime.sandbox_processor.SandboxProcessor", _Sandbox)
        with pytest.raises(CLIError, match="could not be read"):
            self._job(word_file, tmp_path)
        assert len(calls) == 2

    def test_a_reply_that_reads_the_second_time_is_used(self, word_file, monkeypatch, tmp_path):
        replies = iter(["Sorry.", json.dumps({"notes": [{"id": "c01", "note": "A."}, {"id": "c02", "note": "B."}]})])

        class _Service:
            def write_footnotes(self, prompt):
                return {"content": next(replies), "model": "m", "prompt_tokens": 10, "completion_tokens": 5, "cost": 0.5}

        class _Sandbox:
            def __init__(self, *_a, **_k):
                self.citation_service = _Service()

        monkeypatch.setattr("src.runtime.sandbox_processor.SandboxProcessor", _Sandbox)
        result, _ = self._job(word_file, tmp_path)
        assert result.cost == 1.0  # both requests are paid for, and both are counted


class TestChoosingTheStandard:
    def _job(self, word_file, tmp_path, **fields):
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        return plugin.run_ui_action(
            {"file_path": str(word_file), "file_name": "essay.docx", **fields}, "heller", None, None, str(out))

    def test_chicago_is_used_when_nothing_is_chosen(self, word_file, model_prompts, tmp_path):
        result = self._job(word_file, tmp_path)
        assert "Chicago Manual of Style" in model_prompts[0]
        assert result.output_filename == "essay (Chicago footnotes).docx"

    def test_another_standard_changes_what_the_model_is_asked_and_the_name_of_the_copy(self, word_file, model_prompts, tmp_path):
        result = self._job(word_file, tmp_path, style="mla")
        assert "MLA Handbook" in model_prompts[0] and "Chicago Manual" not in model_prompts[0]
        assert result.output_filename == "essay (MLA footnotes).docx"
        assert "MLA-style footnotes" in result.summary

    def test_a_standard_that_does_not_exist_is_refused_with_the_list(self, word_file, model_prompts, tmp_path):
        with pytest.raises(CLIError, match="chicago, mla, oscola, sbl"):
            self._job(word_file, tmp_path, style="apa")
        assert model_prompts == []

    def test_the_command_takes_the_standard_with_a_flag(self, word_file, model_prompts):
        args = argparse.Namespace(input_file=str(word_file), output_file=None, dry_run=False, style="sbl")
        CitationsPlugin().run(args, "heller", None, None, None, None)
        assert "SBL Handbook" in model_prompts[0]
        assert (Path(word_file).parent / "essay (SBL footnotes).docx").exists()

    def test_the_flag_only_accepts_known_standards(self):
        parser = argparse.ArgumentParser()
        plugin.register_subparsers(parser.add_subparsers(dest="command"))
        assert parser.parse_args(["citations", "-i", "a.docx", "-s", "oscola"]).style == "oscola"
        with pytest.raises(SystemExit):
            parser.parse_args(["citations", "-i", "a.docx", "-s", "apa"])

    def test_the_offer_beside_an_attachment_uses_the_usual_standard_and_says_so(self, word_file):
        offer = plugin.attachment_offers("essay.docx", word_file)[0]
        assert offer.fields == {"style": "chicago"}

    def test_every_standard_produces_a_complete_prompt(self, word_file):
        import sys

        document = sys.modules["_pu_citations_footnotes"].CitationDocument(word_file)
        for key, style in sys.modules["_pu_citations_footnotes"].STYLES.items():
            prompt = document.prompt_for(document.sites, key)
            assert style.full_name in prompt and "%(" not in prompt, key


class TestTheCommand:
    def _args(self, **kw):
        return argparse.Namespace(input_file=kw.pop("input_file"), output_file=kw.pop("output_file", None),
                                  dry_run=kw.pop("dry_run", False))

    def test_the_copy_is_written_beside_the_original_by_default(self, word_file, model_prompts, capsys):
        CitationsPlugin().run(self._args(input_file=str(word_file)), "heller", None, None, None, None)
        assert (Path(word_file).parent / "essay (Chicago footnotes).docx").exists()
        out = capsys.readouterr().out
        assert "Turned 2 of 2 citations" in out and "Cost: $0.0100" in out

    def test_the_output_flag_chooses_where_the_copy_goes(self, word_file, model_prompts, tmp_path):
        target = tmp_path / "elsewhere.docx"
        CitationsPlugin().run(self._args(input_file=str(word_file), output_file=str(target)), "heller", None, None, None, None)
        assert target.exists()

    def test_a_dry_run_shows_what_would_be_sent_and_calls_no_model(self, word_file, model_prompts, capsys):
        CitationsPlugin().run(self._args(input_file=str(word_file), dry_run=True), "heller", None, None, None, None)
        assert model_prompts == []
        out = capsys.readouterr().out
        assert "2 citations found" in out and "1 request(s)" in out
        assert not (Path(word_file).parent / "essay (Chicago footnotes).docx").exists()

    def test_a_missing_file_is_an_error_with_advice(self, tmp_path):
        with pytest.raises(CLIError, match="Choose a Word document"):
            CitationsPlugin().run(self._args(input_file=str(tmp_path / "nope.docx")), "heller", None, None, None, None)
