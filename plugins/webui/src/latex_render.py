"""Turns a complete LaTeX document into a picture, using a TeX program already on this computer.

A model sometimes writes a whole LaTeX document (a plot, a diagram, a page of
typeset text). This compiles it the way you would at a terminal and hands back
a PNG image of the first page. Nothing is downloaded or bundled: if no TeX
program is installed, ``find_engine()`` says so and the chat simply keeps
showing the code.

Because the document came from a model that read somebody's file, it is
treated as untrusted: programs are run with shell commands switched off, TeX is
told not to read or write outside its own scratch folder, and the run is
stopped after a time limit.
"""

from __future__ import annotations

import base64
import glob
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

TIME_LIMIT_SECONDS = 60
# Width of the picture, as dots per inch of the page. 200 stays sharp on a
# high-resolution screen without producing an enormous file.
IMAGE_DPI = 200
# A document bigger than this is not a figure.
MAX_SOURCE_CHARS = 200_000

# In the order tried. Each entry is the program and the options that make it
# safe and non-interactive for that program.
_ENGINES = [
    ("pdflatex", ["-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error"]),
    ("xelatex", ["-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error"]),
    ("lualatex", ["--no-shell-escape", "--interaction=nonstopmode", "--halt-on-error"]),
    ("tectonic", ["--untrusted"]),
]


def _search_path() -> str:
    """The folders to look in: this program's own search list, plus the places TeX installers use.

    A program started from a menu or icon, rather than a terminal, often does
    not inherit the list of folders a terminal has, and MacTeX (including the
    Homebrew cask) installs into ``/Library/TeX/texbin``, which is only added
    in terminals.
    """
    extra = [
        "/Library/TeX/texbin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        str(Path.home() / ".TinyTeX" / "bin" / "universal-darwin"),
    ]
    # A TeX Live install lives in a year-numbered folder, newest first.
    for pattern in ("/usr/local/texlive/*/bin/*", str(Path.home() / "texlive/*/bin/*")):
        extra += sorted(glob.glob(pattern), reverse=True)
    return os.pathsep.join([os.environ.get("PATH", ""), *extra])


def find_engine() -> Optional[tuple[str, list[str]]]:
    """Finds a TeX program on this computer, or None if there isn't one.

    Returns the full path to the program and the safety options to run it
    with.
    """
    search = _search_path()
    for name, options in _ENGINES:
        path = shutil.which(name, path=search)
        if path:
            return path, options
    return None


_MATH_PACKAGES = r"\usepackage{amsmath,amssymb}"


def render(source: str) -> dict:
    """Compiles a LaTeX document and returns its first page as a picture.

    ``source`` is the full document text, starting with ``\\documentclass``.
    The result is a dictionary: ``{"image": "data:image/png;base64,..."}`` on
    success, or ``{"error": "..."}`` with a message a person can act on
    (no TeX installed, a mistake in the document, or the time limit).
    """
    if len(source) > MAX_SOURCE_CHARS:
        return {"error": "This document is too large to render."}
    engine = find_engine()
    if engine is None:
        return {
            "error": "No LaTeX program is installed on this computer, so this can only be shown as code. "
            "Installing MacTeX (macOS) or TeX Live (Windows, Linux) lets it be drawn here."
        }
    result = _compile(source, engine)
    # Models often use \dfrac, \mathbb and friends without loading the
    # packages that define them, which a hand-written document would have done.
    # If the document stopped on an unknown command, try once more with the
    # standard maths packages added, and keep that result only if it works.
    if "error" in result and "Undefined control sequence" in result["error"]:
        added = re.sub(r"(\\documentclass(?:\[[^\]]*\])?\{[^}]*\})", lambda m: m.group(1) + _MATH_PACKAGES, source, count=1)
        if added != source:
            retry = _compile(added, engine)
            if "image" in retry:
                return retry
    return result


def _compile(source: str, engine: tuple[str, list[str]]) -> dict:
    """Runs one compile of ``source`` and returns the picture or the error."""
    program, options = engine

    with tempfile.TemporaryDirectory(prefix="pu_latex_") as scratch:
        folder = Path(scratch)
        (folder / "figure.tex").write_text(source, encoding="utf-8")
        # "p" is TeX's "paranoid" setting: no absolute paths, nothing outside
        # the working folder.
        environment = {**os.environ, "PATH": _search_path(), "openin_any": "p", "openout_any": "p"}
        try:
            run = subprocess.run(
                [program, *options, "figure.tex"],
                cwd=folder,
                env=environment,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=TIME_LIMIT_SECONDS,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {"error": f"LaTeX took longer than {TIME_LIMIT_SECONDS} seconds and was stopped."}
        except OSError as err:
            return {"error": f"LaTeX could not be started: {err}"}

        pdf = folder / "figure.pdf"
        if run.returncode != 0 or not pdf.exists():
            return {"error": _first_error(run.stdout + "\n" + run.stderr, folder)}
        return _first_page_as_png(pdf)


def _first_error(output: str, folder: Path) -> str:
    """Picks the line of the TeX log that says what went wrong."""
    log = folder / "figure.log"
    text = log.read_text(errors="replace") if log.exists() else output
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("!") or line.lower().startswith("error:"):
            return "\n".join(lines[index : index + 3]).strip()
    return "LaTeX could not compile this document."


def _first_page_as_png(pdf: Path) -> dict:
    """Draws page one of a PDF as a PNG picture."""
    import fitz  # PyMuPDF, already a requirement

    with fitz.open(pdf) as document:
        if document.page_count == 0:
            return {"error": "LaTeX produced an empty document."}
        pixmap = document[0].get_pixmap(dpi=IMAGE_DPI, alpha=False)
        png = pixmap.tobytes("png")
    return {"image": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}
