"""PU_AISandbox Citations plugin: turns a Word document's citations into footnotes.

Implements the ``citations`` command. A Word document written with Zotero
(the reference manager's Word plug-in) holds its citations as author-date
references such as (Scheid 2006, 289). This plugin finds them, asks an AI
model to write each as a footnote in the chosen standard (Chicago, MLA, OSCOLA
or SBL; Chicago unless the settings or the request say otherwise) from the
details Zotero keeps about the source, and writes a new copy of the document
with the footnotes in place. The original is never changed.

The same work is offered in the web interface in two places, both without the
web interface knowing anything about footnotes:

- the plug icon's list of actions (``ui_action`` below), and
- a button beside a Word document attached with the + button
  (``attachment_offers`` below, see ``UiAttachmentOffer`` in
  ``src/runtime/ui_action.py``).

Where the work happens: ``src/footnotes.py`` knows about Word files and what to
ask; ``src/services/citation_service.py`` makes the request to the model.
"""

from __future__ import annotations

import argparse
import functools
import sys
from pathlib import Path
from typing import Optional

from src.runtime.plugin import register_plugin_module

_PLUGIN_DIR = Path(__file__).parent

# Each of this plugin's own files, filed under the name core looks for it by.
# See register_plugin_module() in src/runtime/plugin.py.
_register = functools.partial(register_plugin_module, _PLUGIN_DIR)

# Settings first, so the service can read CITATIONS_ROLE through src.settings.
_register("pu_plugin.citations.settings", "src/settings.py")
_register("_pu_citations_footnotes", "src/footnotes.py")
_register("src.services.citation_service", "src/services/citation_service.py")

from src.cli import add_common_flags  # noqa: E402
from src.errors import CLIError  # noqa: E402
from src.runtime.ui_action import UiAction, UiAttachmentOffer, UiField, UiJobResult  # noqa: E402
from src.runtime.ui_action import field_text  # noqa: E402
from src.settings import CITATIONS_ROLE, CITATIONS_STYLE  # noqa: E402

# How many citations go to the model in one request. Each becomes a footnote of a
# few dozen words, so this keeps every reply well inside what a model will write.
_CITATIONS_PER_REQUEST = 20

ACTION_ID = "citations_to_footnotes"


def _footnotes():
    return sys.modules["_pu_citations_footnotes"]


def _style(key: Optional[str]):
    """The citation style asked for (the settings' choice if none), or a CLIError listing the ones there are."""
    footnotes = _footnotes()
    try:
        return footnotes.get_style(key or CITATIONS_STYLE)
    except footnotes.CitationError as e:
        raise CLIError(str(e)) from e


def _output_name(name: str, style) -> str:
    """What the new copy of a document is called: ``essay.docx`` becomes ``essay (Chicago footnotes).docx``."""
    return f"{Path(name).stem} ({style.label} footnotes).docx"


def _summary(result, style) -> str:
    """What a finished conversion did, in a few sentences the person can act on."""
    parts = [
        f"Turned {result.converted} of {result.total} citations into {style.label}-style footnotes: "
        f"{result.new_footnotes} new footnotes in the text"
        + (f" and {result.inline} citations written out inside footnotes that were already there" if result.inline else "")
        + ". Please read them over in Word before using the document."
    ]
    if result.problems:
        shown = result.problems[:8]
        more = len(result.problems) - len(shown)
        parts.append("Worth a look:\n" + "\n".join(f"- {p}" for p in shown)
                     + (f"\n- ...and {more} more." if more > 0 else ""))
    return "\n\n".join(parts)


def _open_document(path: Optional[str], name: str):
    """The document opened for conversion, or a CLIError saying what is wrong with it."""
    footnotes = _footnotes()
    if not path or not name.lower().endswith(".docx"):
        raise CLIError("Choose a Word document (.docx). Older .doc files need to be saved as .docx first.")
    try:
        document = footnotes.CitationDocument(path)
    except footnotes.CitationError as e:
        raise CLIError(str(e)) from e
    if not document.sites:
        raise CLIError(
            f"'{name}' has no Zotero citations in it. Only citations inserted with Zotero's Word "
            "plug-in can be turned into footnotes; a reference typed by hand is not recognised."
        )
    return document


def _style_choices() -> list[dict]:
    return [{"value": k, "label": v.label} for k, v in _footnotes().STYLES.items()]


def _groups(document) -> list:
    size = _CITATIONS_PER_REQUEST
    return [document.sites[i:i + size] for i in range(0, len(document.sites), size)]


def _footnotes_for(service, prompt: str) -> dict:
    """One group's reply, read as data. A reply that can't be read is asked for once more."""
    footnotes = _footnotes()
    total = {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0}
    for attempt in (1, 2):
        reply = service.write_footnotes(prompt)
        for key in total:
            total[key] += reply[key] or 0
        try:
            return {"data": footnotes.parse_reply(reply["content"]), **total}
        except ValueError as e:
            if attempt == 2:
                raise CLIError(
                    f"The model's reply could not be read ({e}). Try again, or choose a different model."
                ) from e
    raise AssertionError("unreachable")  # pragma: no cover


def convert_document(
    document, destination: Path, professor: str, model: Optional[str], *,
    temperature: Optional[float] = None, top_p: Optional[float] = None, max_tokens: Optional[int] = None,
    on_progress=None, style: Optional[str] = None,
):
    """Write a copy of an opened document with its citations turned into footnotes.

    Both the command and the web interface's job come through here, so they do
    the same thing.

    Args:
        document: The document, from ``CitationDocument``.
        destination: Where to write the new copy.
        professor: Whose key and budget the model's work is charged to.
        model: The model to use, or ``None`` for this plugin's usual choice.
        temperature, top_p, max_tokens: Optional overrides of how the model
            writes; ``None`` leaves each as the plugin's own.
        on_progress: Told ``(groups done, groups in all)`` after each group.
        style: The citation standard, a key of ``STYLES``; ``None`` for the
            one in the settings.

    Returns:
        ``(result, used)``: what changed, and the tokens and cost the model's
        work added up to.
    """
    # Imported here, never at the top of the file: see the note on
    # SandboxProcessor in CLAUDE.md.
    from src.runtime.sandbox_processor import SandboxProcessor

    chosen = _style(style)
    sandbox = SandboxProcessor(professor, model=model, temperature=temperature, top_p=top_p, max_tokens=max_tokens)
    groups = _groups(document)
    edits: dict = {"notes": []}
    used = {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0}
    for done, group in enumerate(groups, 1):
        reply = _footnotes_for(sandbox.citation_service, document.prompt_for(group, chosen.key))
        edits["notes"].extend(reply["data"].get("notes", []))
        for key in used:
            used[key] += reply[key]
        if on_progress:
            on_progress(done, len(groups))
    result = document.apply(edits)
    document.save(destination)
    return result, used


class CitationsPlugin:
    """Turns a Word document's Zotero citations into footnotes in a chosen standard."""

    # Which models this plugin's work should use. Required of every plugin —
    # see src/runtime/model_role.py and the loader's _declares_model_roles().
    model_roles = {"citations": CITATIONS_ROLE}

    commands: list[str] = ["citations"]

    # Declared here, assigned below the class, for the reason given in
    # plugins/transcription/plugin.py: the web interface looks for it on the
    # plugin instance.
    ui_action: "UiAction"

    def register_subparsers(self, subparsers: argparse._SubParsersAction) -> None:
        """Register the ``citations`` command and its flags."""
        p = subparsers.add_parser(
            "citations",
            help="Turn the Zotero citations in a Word document into footnotes (Chicago, MLA, OSCOLA or SBL)",
        )
        p.add_argument("-i", "--input", dest="input_file", required=True, metavar="FILE",
                       help="The Word document (.docx) whose citations are to become footnotes")
        p.add_argument("-s", "--style", dest="style", choices=list(_footnotes().STYLES), default=None,
                       help=f"Citation standard for the footnotes (default: {CITATIONS_STYLE})")
        add_common_flags(p)   # -o, -m, -t, -T, -M, --dry-run

    def run(
        self,
        args: argparse.Namespace,
        professor: str,
        model: Optional[str],
        temperature: Optional[float],
        top_p: Optional[float],
        max_tokens: Optional[int],
    ) -> None:
        """Run the ``citations`` command: write a copy of the document with footnotes in place of citations.

        Args:
            args: The parsed command-line flags: ``input_file`` (the document)
                  and optionally ``output_file`` (where to write the copy;
                  by default beside the original, named "... (Chicago
                  footnotes).docx"), ``style`` and ``dry_run``.
            professor: The NetID whose key and budget the work is charged to.
            model: The model named with ``-m``, or ``None`` for the usual one.
            temperature, top_p, max_tokens: Optional overrides of how the model writes.

        Raises:
            CLIError: If the file is not a Word document, has no Zotero
                      citations, or the model's reply can't be used.
        """
        source = Path(args.input_file)
        document = _open_document(str(source) if source.is_file() else None, source.name)
        style = _style(getattr(args, "style", None))
        destination = Path(args.output_file) if getattr(args, "output_file", None) else source.with_name(_output_name(source.name, style))

        if getattr(args, "dry_run", False):
            groups = _groups(document)
            first = document.prompt_for(groups[0], style.key)
            print(f"{len(document.sites)} citations found; they would be sent in {len(groups)} request(s).")
            print(f"The first request is {len(first):,} characters long. It begins:\n\n{first[:1500]}\n...")
            print(f"\nThe new copy would be written to: {destination}")
            return

        print(f"Found {len(document.sites)} citations. Asking the model for footnotes...")
        result, used = convert_document(
            document, destination, professor, model,
            temperature=temperature, top_p=top_p, max_tokens=max_tokens, style=style.key,
            on_progress=lambda done, total: print(f"  {done} of {total} request(s) done."),
        )
        print("\n" + _summary(result, style))
        print(f"\nWrote {destination}")
        if used["cost"]:
            print(f"Cost: ${used['cost']:.4f} ({used['prompt_tokens']:,} tokens in, {used['completion_tokens']:,} out)")

    def run_ui_action(
        self,
        fields: dict,
        professor: str,
        model: Optional[str],
        on_progress,
        output_dir: str,
        on_page_text=None,
    ) -> UiJobResult:
        """Run the web interface's "turn citations into footnotes" job.

        Args:
            fields: The submitted form: ``file_path`` (where the web interface
                    saved the upload), ``file_name`` (what it was called) and
                    ``style`` (the citation standard; blank for the usual one).
            professor: Whose key and budget the work is charged to.
            model: The model chosen in the browser, or ``None`` for the usual one.
            on_progress: Told ``(groups done, groups in all)`` after each group.
            output_dir: The folder the finished document is written to.
            on_page_text: Unused; there is no text to show page by page.

        Returns:
            The finished document, with a plain-English summary of what changed
            and what is worth checking.

        Raises:
            CLIError: As for the command.
        """
        path = fields.get("file_path")
        name = fields.get("file_name") or (Path(path).name if path else "")
        document = _open_document(path, name)
        style = _style(field_text(fields, "style"))
        destination = Path(output_dir) / _output_name(name, style)
        result, used = convert_document(document, destination, professor, model, on_progress=on_progress, style=style.key)
        return UiJobResult(
            output_path=str(destination), output_filename=destination.name, summary=_summary(result, style),
            prompt_tokens=used["prompt_tokens"], completion_tokens=used["completion_tokens"], cost=used["cost"],
        )

    def attachment_offers(self, filename: str, path: str) -> list[UiAttachmentOffer]:
        """What this plugin offers beside a file attached in the chat: its job, for a Word document with Zotero citations.

        Args:
            filename: The file's name as the person knows it.
            path: Where the file is on disk for the moment.

        Returns:
            One offer if this is a .docx with citations in it, otherwise none.
        """
        if not filename.lower().endswith(".docx"):
            return []
        count = _footnotes().count_citations(path)
        if not count:
            return []
        style = _style(None)
        return [UiAttachmentOffer(
            action_id=ACTION_ID,
            fields={"style": style.key},
            label=(f"Turn the citation into a {style.label} footnote" if count == 1
                   else f"Turn the {count:,} citations into {style.label} footnotes"),
            warning=(
                "Only the citations and your bibliography are sent to the model, not the rest of your text. "
                "This takes a minute or two and is charged to your usage like any other request. "
                "Your original file is not changed: you get a new copy with the footnotes in it."
            ),
        )]


plugin = CitationsPlugin()

ui_action = UiAction(
    id=ACTION_ID,
    label="Turn citations into footnotes (Word, Zotero)",
    command="citations",
    fields=[
        UiField(name="file", label="Word document with Zotero citations", kind="file"),
        UiField(name="style", label="Citation standard", kind="select", choices=_style_choices(),
                default=CITATIONS_STYLE),
    ],
    progress_verb="Writing footnotes",
)

# jobs.py looks for ui_action on the plugin *instance*, not this module.
plugin.ui_action = ui_action
