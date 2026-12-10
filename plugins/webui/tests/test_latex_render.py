"""Tests for plugins/webui/src/latex_render.py: drawing a model's LaTeX document with a TeX program on this computer."""

from __future__ import annotations

import subprocess
import sys

import pytest

pytestmark = pytest.mark.usefixtures("_configured_professors", "_no_passphrase")


@pytest.fixture
def latex():
    return sys.modules["_pu_webui_latex_render"]


class TestRender:
    def test_says_what_to_install_when_there_is_no_tex(self, latex, monkeypatch):
        monkeypatch.setattr(latex, "find_engine", lambda: None)
        result = latex.render(r"\documentclass{article}")
        assert "MacTeX" in result["error"] and "image" not in result

    def test_a_document_that_is_too_large_is_refused(self, latex):
        assert "too large" in latex.render("x" * (latex.MAX_SOURCE_CHARS + 1))["error"]

    def test_tex_is_run_with_shell_commands_off_and_confined_to_its_folder(self, latex, monkeypatch):
        seen = {}

        def fake_run(command, **kwargs):
            seen.update(command=command, env=kwargs["env"], timeout=kwargs["timeout"])
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(latex, "find_engine", lambda: ("/usr/bin/pdflatex", ["-no-shell-escape"]))
        monkeypatch.setattr(latex.subprocess, "run", fake_run)
        result = latex.render(r"\documentclass{article}")
        assert "-no-shell-escape" in seen["command"]
        assert seen["env"]["openin_any"] == "p" and seen["env"]["openout_any"] == "p"
        assert seen["timeout"] == latex.TIME_LIMIT_SECONDS
        assert "stopped" in result["error"]

    def test_a_mistake_in_the_document_is_reported_from_the_log(self, latex, monkeypatch):
        def fake_run(command, cwd, **kwargs):
            (cwd / "figure.log").write_text("noise\n! Undefined control sequence.\nl.3 \\oops\n")
            return subprocess.CompletedProcess(command, 1, "", "")

        monkeypatch.setattr(latex, "find_engine", lambda: ("/usr/bin/pdflatex", []))
        monkeypatch.setattr(latex.subprocess, "run", fake_run)
        assert "Undefined control sequence" in latex.render(r"\documentclass{article}")["error"]

    def test_a_finished_document_comes_back_as_a_png(self, latex, monkeypatch):
        import fitz

        def fake_run(command, cwd, **kwargs):
            document = fitz.open()
            document.new_page(width=100, height=100)
            document.save(cwd / "figure.pdf")
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(latex, "find_engine", lambda: ("/usr/bin/pdflatex", []))
        monkeypatch.setattr(latex.subprocess, "run", fake_run)
        assert latex.render(r"\documentclass{article}")["image"].startswith("data:image/png;base64,")


class TestEndpoint:
    def test_the_route_hands_the_document_to_the_renderer(self, unlocked_client, latex, monkeypatch):
        monkeypatch.setattr(latex, "render", lambda source: {"image": "data:image/png;base64,AAAA", "echo": source})
        resp = unlocked_client.post("/api/latex/render", json={"source": "doc"})
        assert resp.status_code == 200 and resp.json()["echo"] == "doc"


class TestFindingTex:
    def test_it_looks_where_mactex_installs_even_when_the_path_does_not_list_it(self, latex, monkeypatch):
        """A program started from an icon does not get the terminal's folder list."""
        monkeypatch.setenv("PATH", "/nonexistent")
        assert "/Library/TeX/texbin" in latex._search_path().split(":")


class TestMissingMathPackages:
    def test_a_document_missing_the_maths_packages_is_retried_with_them(self, latex, monkeypatch):
        import fitz

        attempts = []

        def fake_run(command, cwd, **kwargs):
            text = (cwd / "figure.tex").read_text()
            attempts.append(text)
            if "amsmath" not in text:
                (cwd / "figure.log").write_text("! Undefined control sequence.\n<argument> \\dfrac\n")
                return subprocess.CompletedProcess(command, 1, "", "")
            document = fitz.open()
            document.new_page(width=50, height=50)
            document.save(cwd / "figure.pdf")
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(latex, "find_engine", lambda: ("/usr/bin/pdflatex", []))
        monkeypatch.setattr(latex.subprocess, "run", fake_run)
        result = latex.render("\\documentclass[tikz,border=10pt]{standalone}\n\\begin{document}x\\end{document}")
        assert "image" in result and len(attempts) == 2
        assert attempts[1].startswith("\\documentclass[tikz,border=10pt]{standalone}\\usepackage{amsmath,amssymb}")

    def test_other_errors_are_not_retried(self, latex, monkeypatch):
        calls = []

        def fake_run(command, cwd, **kwargs):
            calls.append(1)
            (cwd / "figure.log").write_text("! Missing $ inserted.\n")
            return subprocess.CompletedProcess(command, 1, "", "")

        monkeypatch.setattr(latex, "find_engine", lambda: ("/usr/bin/pdflatex", []))
        monkeypatch.setattr(latex.subprocess, "run", fake_run)
        assert "Missing $" in latex.render("\\documentclass{article}")["error"] and len(calls) == 1
