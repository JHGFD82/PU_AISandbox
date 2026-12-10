"""Background job runner for plugin actions started from the webui composer.

A plugin that declares a module-level ``ui_action`` (``src/runtime/ui_action.py``)
and implements ``run_ui_action`` can be triggered from a conversation's
composer (translate, transcribe, and any future plugin that opts in the
same way). Running it is a multi-minute, many-page operation, so it always
happens on a background thread rather than blocking an HTTP request — the
thread appends progress/result/error messages to the conversation as it
goes, and the conversation is "locked" (``active_job_id`` set) to ordinary
chat for as long as it runs.

Registered by ``plugins/webui/plugin.py`` into ``sys.modules`` under the
flat, dot-free name ``_pu_webui_jobs`` — same convention as this plugin's
other internal-only files (``auth.py``, ``conversation.py``, ...), and for
the same reason: see ``app.py``'s module docstring for why a real relative
import doesn't work here.

Job state (the ``JobStore`` below) is deliberately **in-memory only, not
persisted to disk**: a webui restart mid-job loses that job's thread and its
tracking entry together, and there's no attempt to resume a job from where
it left off. What restart behavior *does* guarantee: ``create_app()``'s
startup sweep (in ``app.py``) clears any conversation whose
``active_job_id`` survived from before the restart (since it lives on the
conversation, which *is* persisted) and leaves a visible "this job was
interrupted" message, rather than leaving that conversation's composer
locked forever with nothing actually running. The way to pick up
interrupted work is the same page-range field every job form already has
— rerun from wherever it stopped, and combine the output files yourself.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from src.errors import InvalidAPIKeyError
from src.paths import CONVERSATIONS_DIRNAME, data_root

logger = logging.getLogger(__name__)

conversation = sys.modules["_pu_webui_conversation"]

if TYPE_CHECKING:
    # For type checkers only — never imported at runtime. At runtime this
    # module is registered under the flat name "_pu_webui_conversation" (see
    # the module docstring), which a type checker has no way to follow back
    # to a file, so annotations mentioning ConversationStore resolved to
    # nothing. This import is by file position, which the checker can follow,
    # and the "if" guard means Python never executes it — so the flat-name
    # registration the plugin loader needs is untouched.
    from .conversation import ConversationStore

def __getattr__(name: str):
    """Resolve ``_CONVERSATIONS_DIR`` on first use, not at import.

    Importing this module must not require knowing where the sandbox keeps
    its files — a freshly downloaded copy doesn't know yet. Present as an
    attribute rather than only a function so that a test can replace it in
    the ordinary way.
    """
    if name == "_CONVERSATIONS_DIR":
        return data_root() / CONVERSATIONS_DIRNAME
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _conversations_dir_for(professor: str) -> Path:
    """The folder holding one person's conversations.

    Asks ``conversation.py`` rather than working it out again here. A job's
    output belongs inside the conversation that asked for it, so if these two
    ever disagreed about where that is, the download link in a saved
    conversation would point at a file that was written somewhere else.

    Resolved on use rather than at import: a freshly downloaded copy of the
    sandbox doesn't yet know where anything lives, and importing must not be
    what forces the question.
    """
    replaced = globals().get("_CONVERSATIONS_DIR")
    if replaced is not None:
        return Path(replaced) / professor
    return conversation.conversations_dir_for(professor)


WRONG_API_KEY_MESSAGE = (
    "The AI service did not accept your API key, so it can't answer.\n\n"
    "To fix this:\n"
    "1. Check your email for a message from OIT with a new API key. If you "
    "didn't receive one, ask OIT to send you a new key.\n"
    "2. Click the gear icon (Settings) at the top of this page.\n"
    "3. Find your name under the people list, open \"Manage keys\", and paste "
    "the new key into \"Replace primary key\".\n"
    "4. Save, close Settings, and send your message again."
)


def user_facing_error_text(error: Exception) -> str:
    """Return the text to show a person for a failed request, in web-interface terms.

    A rejected API key gets step-by-step instructions for replacing it in
    Settings; any other error keeps its own message.
    """
    if isinstance(error, InvalidAPIKeyError):
        return WRONG_API_KEY_MESSAGE
    return str(error)


def new_job_id() -> str:
    """Generate a short, unique id for a new job, e.g. 'job_4f2a1c9de4b7a501'."""
    return "job_" + uuid.uuid4().hex[:16]


def discard_output_dir_if_empty(output_dir: Path) -> bool:
    """Remove a job's output directory if the job left nothing in it.

    A job's output folder has to exist before the plugin runs, because the
    plugin is handed the path and writes its result into it. But a job that
    fails, or that produces no file at all, leaves an empty folder behind
    for good — and those accumulate one per run, forever. This installation
    had 1,198 of them against 606 real ones.

    Removing it only when it is empty means a real output is never at risk:
    if there is anything inside, this does nothing.

    Args:
        output_dir: The directory ``job_output_dir()`` returned for this job.

    Returns:
        ``True`` if the directory was removed, ``False`` if it was kept
        (because it had contents) or was already gone.
    """
    try:
        if not output_dir.is_dir() or any(output_dir.iterdir()):
            return False
        output_dir.rmdir()
        return True
    except OSError as e:
        # Never let tidying up be the thing that fails a finished job.
        logger.debug("Could not remove empty job output directory %s: %s", output_dir, e)
        return False


def job_output_dir(professor: str, job_id: str, base_dir: Optional[Path] = None,
                   conversation_id: Optional[str] = None) -> Path:
    """Return the directory a job's one output file should be written into, creating it if needed.

    Inside the conversation's own folder — ``{conversation_id}/outputs/{job_id}/``,
    wherever that person's conversations are kept — when the conversation is known, so that what a job produced sits with the
    conversation that asked for it, the documents it was given, and the note of
    the settings that produced them — a whole piece of work in one place, which
    is the point of the folder. A job whose conversation isn't known falls back
    to ``_job_outputs/{job_id}/`` beside them.

    Either way it lives with the conversation storage rather than in a system
    temp directory, so a finished job's output survives at least as long as the
    conversation that references it — a temp directory can be cleaned up by the
    OS at any time, which would silently break a "download this" link sitting in
    a saved conversation.

    Kept in a folder of its own per job rather than all together, so two runs
    that happen to name their output the same thing cannot overwrite one
    another.

    Args:
        professor: The professor this job runs under.
        job_id: The job's unique id (see ``new_job_id()``).
        conversation_id: The conversation this job was started from. ``None``
                         for a job with no conversation, which keeps the older
                         shared location.
        base_dir: Override for the folder every person's conversations sit
                  under, with this person's own inside it. ``None`` (the normal
                  case) works out where theirs belong, which may be a shared
                  folder. Tests point it at a temporary directory.

    Returns:
        The absolute path to the (now-existing) output directory.
    """
    root = (base_dir / professor if base_dir is not None
            else _conversations_dir_for(professor))
    if conversation_id and conversation._CONVERSATION_ID_RE.fullmatch(conversation_id):
        d = root / conversation_id / "outputs" / job_id
    else:
        d = root / "_job_outputs" / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def discard_scratch_dir(fields: dict) -> None:
    """Delete the scratch folder holding a job's uploaded files, if it had one.

    A browser sends the contents of a chosen file, never its location, so
    the bytes have to be written down somewhere before a plugin can open
    them. That somewhere is a scratch folder outside the person's own data:
    the file already exists where they chose to keep it, and a second copy
    filed inside their usage history — growing with every job, forever —
    serves nobody.

    Called however the job ends. Cleaning up is never allowed to be the
    thing that fails a job that already finished.

    Args:
        fields: The job's field values, which carry the scratch folder under
                ``_scratch_dir`` when the job was started with uploads.
    """
    scratch = fields.get("_scratch_dir")
    if not scratch:
        return
    try:
        shutil.rmtree(scratch, ignore_errors=True)
    except Exception as e:
        logger.debug("Could not remove scratch upload folder %s: %s", scratch, e)


def resolve_output_path(
    netid: str, job_id: str, output_filename: Optional[str],
    stored_path: Optional[str] = None, conversation_id: Optional[str] = None,
) -> Optional[Path]:
    """Work out where a finished job's output file is *now*.

    Rebuilt from three things that don't move — whose data it is, which job
    produced it, and what the file is called — rather than read back from a
    path recorded when the job ran.

    An absolute path is a fact about one machine at one moment. It stops
    being true when the folder is renamed, the data folder is moved, the
    repository is re-cloned somewhere else, or a backup is restored to a
    different place. Renaming people to netIDs broke every stored path at
    once, which is how this was found; moving the data folder would have
    done it again.

    Rebuilding also makes the result *safe by construction*: the path can
    only ever land inside this person's job-output directory, because that
    is the only thing it is built from. Serving a path read out of a file
    means serving whatever that file happens to say.

    Args:
        netid: Whose data this is. Callers get this from a validated
               source, never straight from a request.
        job_id: The job that produced the file.
        output_filename: The file's name, as recorded on the job result.
        stored_path: The old recorded absolute path, used only when
                     *output_filename* is missing — records written before
                     filenames were kept have nothing else to go on.
        conversation_id: The conversation the job ran in, when known. Its own
                         folder is looked in first; jobs that ran before
                         outputs were kept there are still found afterwards.

    Returns:
        The path to the file, or ``None`` if there is nothing to point at.
        Existence is *not* checked; the caller decides what a missing file
        means.
    """
    if output_filename:
        # basename() because the filename is echoed from the plugin that
        # produced it. Everything else here is trusted, so this is the only
        # component that could carry a path separator.
        name = os.path.basename(output_filename)
        if conversation_id:
            in_conversation = job_output_dir(
                netid, job_id, conversation_id=conversation_id
            ) / name
            if in_conversation.exists():
                return in_conversation
        # Jobs run before outputs moved into the conversation's own folder are
        # still where they were. Checked second so a file that has moved is
        # found in its new home first, and left in place either way — a
        # download link in a saved conversation goes on working.
        return job_output_dir(netid, job_id) / name
    return Path(stored_path) if stored_path else None


@dataclass
class Job:
    """One background plugin job's tracked state, for the lifetime of this process only.

    Args:
        id: The job's unique id.
        professor: Which professor's API key/budget this job runs under.
        conversation_id: The conversation this job was started from, and
                         where its progress/result/error messages land.
        action_id: The ``UiAction.id`` this job is running (e.g.
                   ``'translate'``).
        status: ``'running'``, ``'done'``, or ``'error'``.
        error: The error message, if ``status`` is ``'error'``. ``None``
               otherwise.
        created_at: When this job was started, as an ISO-8601 string.
    """

    id: str
    professor: str
    conversation_id: str
    action_id: str
    status: str = "running"
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())


class JobStore:
    """In-memory, process-lifetime registry of background jobs.

    See this module's docstring for why this is deliberately not persisted
    — a fresh process always starts with an empty store, which is exactly
    what makes ``app.py``'s startup sweep able to treat "any conversation
    with an ``active_job_id`` right now" as unambiguously stale.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        # Re-entrant, because close() asks running() while holding it.
        self._lock = threading.RLock()
        # Why new jobs are being turned away, or None while they are taken.
        # See close().
        self._closed_because: Optional[str] = None

    def add(self, job: Job) -> None:
        """Start keeping track of *job*.

        Raises:
            RuntimeError: If the store is closed (see ``close()``), saying why.
        """
        with self._lock:
            if self._closed_because is not None:
                raise RuntimeError(self._closed_because)
            self._jobs[job.id] = job

    def close(self, why: str) -> bool:
        """Stop taking new jobs, so that the sandbox can restart without losing one.

        Only done when nothing is running and nothing else has closed the store
        already, both decided at once: asking "is anything running?" and then
        closing would leave a gap for a job to start in, and that job would be
        thrown away by the restart.

        Args:
            why: What somebody starting a job is told while it stays closed,
                 e.g. that the sandbox is about to restart.

        Returns:
            True if this call closed the store. False if a job is running, or
            the store was already closed for something else — ``running()``
            tells the two apart.
        """
        with self._lock:
            if self._closed_because is not None or self.running():
                return False
            self._closed_because = why
            return True

    def reopen(self) -> None:
        """Take new jobs again, after whatever closed the store did not restart after all."""
        with self._lock:
            self._closed_because = None

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def running(self) -> int:
        """Return how many jobs are going on right now.

        Asked before anything that restarts the sandbox. A job lives only in
        this process's memory (see this module's docstring), so restarting
        does not pause a translation halfway through — it destroys it, with
        nothing to resume from and the person's document still unconverted.
        """
        with self._lock:
            return sum(1 for job in self._jobs.values() if job.status == "running")

    def set_status(self, job_id: str, status: str, error: Optional[str] = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.status = status
                job.error = error


def find_plugin_for_action(plugins: dict, action_id: str) -> Optional[Any]:
    """Return the installed plugin whose declared ``ui_action.id`` matches *action_id*.

    Args:
        plugins: The command-name-to-plugin mapping ``load_plugins()``
                 returns — the same dict this project already builds for
                 CLI dispatch, reused here since it's already "every
                 installed plugin," just keyed by command name instead of
                 by action id.
        action_id: The ``UiAction.id`` requested (e.g. ``'translate'``).

    Returns:
        The plugin object, or ``None`` if no installed plugin declares a
        ``ui_action`` with this id.
    """
    seen: set[int] = set()
    for p in plugins.values():
        if id(p) in seen:
            continue
        seen.add(id(p))
        action = getattr(p, "ui_action", None)
        if action is not None and action.id == action_id:
            return p
    return None


def list_ui_actions(plugins: dict) -> list[Any]:
    """Return every distinct plugin-declared ``UiAction``, for the composer's action picker.

    Args:
        plugins: The command-name-to-plugin mapping ``load_plugins()``
                 returns.

    Returns:
        One ``UiAction`` per *distinct declared action*, in no particular
        order.

    Note:
        Deduplicates by the resolved ``UiAction`` object's own identity, not
        by the plugin object's — a plugin registered under more than one
        command (e.g. the transcription plugin owns both ``transcribe``
        and ``transcription_review``) can be wrapped in a *different*
        ``DispatchPlugin`` instance per command whenever a language
        extension plugin is installed (see ``dispatch_plugin.py``'s
        ``__getattr__``), so ``plugins.values()`` can yield two distinct
        wrapper objects that both proxy to the very same ``ui_action``.
        Deduping by wrapper identity would miss that and list the same
        action twice; deduping by the action itself doesn't.
    """
    seen: set[int] = set()
    actions = []
    for p in plugins.values():
        action = getattr(p, "ui_action", None)
        if action is None or id(action) in seen:
            continue
        seen.add(id(action))
        actions.append(action)
    return actions


def attachment_offers(plugins: dict, filename: str, path: str) -> list[dict]:
    """Ask every installed plugin what it could do with a file that has just been attached.

    A plugin answers through the optional ``attachment_offers(filename, path)``
    method described at ``UiAttachmentOffer``. This function knows nothing of
    what any plugin offers; it only collects the answers, so that the attach
    button works the same whichever plugins are installed.

    Args:
        plugins: The command-name-to-plugin mapping ``load_plugins()`` returns.
        filename: The file's name as the person knows it.
        path: Where the file is on disk for the moment, readable by a plugin
              that wants to look inside. It is deleted straight afterwards.

    Returns:
        One ``{'action_id', 'label', 'warning'}`` dictionary per offer, ready
        to send to the browser; usually an empty list. A plugin that fails to
        answer is skipped, and so is an offer of a job no installed plugin
        declares: neither may get in the way of attaching a file.
    """
    offers: list[dict] = []
    asked: set[int] = set()
    for plugin in plugins.values():
        if id(plugin) in asked:
            continue
        asked.add(id(plugin))
        ask = getattr(plugin, "attachment_offers", None)
        if ask is None:
            continue
        try:
            found = ask(filename, path) or []
        except Exception:  # noqa: BLE001 - a plugin's bug must not stop a file being attached
            logger.warning("A plugin failed to say what it could do with %r.", filename, exc_info=True)
            continue
        for offer in found:
            if find_plugin_for_action(plugins, offer.action_id) is None:
                logger.warning("A plugin offered %r, which no installed plugin declares.", offer.action_id)
                continue
            if any(o["action_id"] == offer.action_id for o in offers):
                continue
            offers.append({"action_id": offer.action_id, "label": offer.label, "warning": offer.warning,
                           "fields": dict(offer.fields)})
    return offers


def start_job(
    *,
    plugins: dict,
    action_id: str,
    fields: dict,
    professor: str,
    model: Optional[str],
    conversation_id: str,
    conversation_store: "ConversationStore",
    job_store: JobStore,
    job_id: Optional[str] = None,
) -> Job:
    """Validate a job request and start it running on a background thread.

    Returns as soon as the thread is launched — this never blocks for the
    job's actual duration. The conversation is marked busy
    (``active_job_id`` set and saved) before this function returns, so a
    ``/api/chat`` call arriving immediately after still sees the lock.

    Args:
        plugins: The command-name-to-plugin mapping ``load_plugins()`` returns.
        action_id: Which plugin action to run (e.g. ``'translate'``).
        fields: The submitted form's values, keyed by each declared
                ``UiField.name`` — passed straight through to the plugin's
                ``run_ui_action``.
        professor: The professor whose API key/budget this job runs under.
        model: The model explicitly requested by the webui's model picker,
               or ``None`` for the plugin's configured default.
        conversation_id: The conversation this job was started from.
        conversation_store: Already constructed for *professor* by the caller.
        job_store: The process-wide ``JobStore`` to register this job in.
        job_id: Use this id instead of generating a new one. The caller
                needs this when a file has to be saved to this job's own
                output directory (``job_output_dir()``) *before* the job
                can be started — see ``app.py``'s ``/api/jobs`` route.
                ``None`` (the default) generates a fresh id here.

    Returns:
        The new ``Job``, with ``status == 'running'``.

    Raises:
        ValueError: If no installed plugin offers *action_id*.
        LookupError: If *conversation_id* doesn't exist for this professor.
        RuntimeError: If that conversation already has a job running.
    """
    plugin = find_plugin_for_action(plugins, action_id)
    if plugin is None or not hasattr(plugin, "run_ui_action"):
        raise ValueError(f"No installed plugin offers the '{action_id}' action.")

    conv = conversation_store.load(conversation_id)
    if conv is None:
        raise LookupError(f"Conversation '{conversation_id}' not found.")
    if conv.active_job_id:
        raise RuntimeError("This conversation already has a job running.")

    job = Job(
        id=job_id or new_job_id(), professor=professor,
        conversation_id=conversation_id, action_id=action_id,
    )
    job_store.add(job)

    conv.active_job_id = job.id
    conversation_store.save(conv)

    thread = threading.Thread(
        target=_run_job,
        args=(plugin, job, fields, professor, model, conversation_store, job_store),
        daemon=True,
    )
    thread.start()
    return job


def _job_message(content: str, kind: str, job_id: str, **extra: Any) -> Any:
    """Return a new message from a job, stamped with the time it was written.

    Args:
        content: What the message says, as the professor will read it.
        kind: Which sort of job message it is — ``'job_notice'``,
              ``'job_progress'``, ``'job_page'``, ``'job_result'`` or
              ``'job_error'`` — which decides how the page shows it.
        job_id: The job it is about.
        **extra: Any further ``Message`` fields this kind carries, such as
                 ``page_number`` or ``output_filename``.
    """
    return conversation.Message(
        role="assistant", content=content, timestamp=datetime.now().isoformat(),
        kind=kind, job_id=job_id, **extra,
    )


def _tell_conversation(
    conversation_store: "ConversationStore", job: Job, content: str, kind: str,
    *, release: bool = False, **extra: Any,
) -> None:
    """Add a message from *job* to the conversation it was started from, and save it.

    Reads the conversation afresh each time, so whatever else was saved to it
    meanwhile is kept. Does nothing if the conversation has been deleted while
    the job ran — there is nowhere left to say anything.

    Args:
        conversation_store: The store for the professor the job runs under.
        job: The job the message is from.
        content: What the message says.
        kind: Which sort of job message it is (see ``_job_message()``).
        release: Also give the conversation's composer back, because this is
                 the job's last word.
        **extra: Any further ``Message`` fields this kind carries.
    """
    conv = conversation_store.load(job.conversation_id)
    if conv is None:
        return
    conv.messages.append(_job_message(content, kind, job.id, **extra))
    if release:
        conv.active_job_id = None
    conversation_store.save(conv)


def _run_job(
    plugin: Any,
    job: Job,
    fields: dict,
    professor: str,
    model: Optional[str],
    conversation_store: "ConversationStore",
    job_store: JobStore,
) -> None:
    """The background thread's body: run the job, and let go of the conversation whatever happens.

    A conversation is held while a job runs in it, so that ordinary chat cannot
    arrive in the middle of one. Letting go of it is therefore not tidying up —
    it is the thing that gives the composer back. The work below records what
    happened and lets go as part of saying so; this makes sure that a failure
    while *recording* cannot be what leaves it held.

    Not called directly outside this module — see ``start_job()``.
    """
    try:
        _carry_out_job(plugin, job, fields, professor, model, conversation_store, job_store)
    except Exception:
        # A plugin that fails is ordinary and is recorded below as a result of
        # its own. Getting here means something in the recording itself broke,
        # which nothing further along can report — this thread has no caller to
        # raise to, so an error let go of here would reach nobody but the
        # server's stderr, as a bare traceback with no job named in it.
        logger.error(
            "Job %s (%s) stopped without recording what happened.",
            job.id, job.action_id, exc_info=True,
        )
    finally:
        _release_conversation(job, conversation_store, job_store)


def _release_conversation(
    job: Job, conversation_store: "ConversationStore", job_store: JobStore,
) -> None:
    """Give the composer back, if the job that was holding it has stopped without doing so.

    Does nothing when the job has released the conversation while recording
    its result. Releases it if recording the result fails or the thread exits
    without reporting an outcome, so the composer is not left locked with
    nothing running behind it.

    Args:
        job: The job that has stopped.
        conversation_store: The store for the professor it ran under.
        job_store: Where the job's outcome is recorded, so a job that stopped
                   without saying how is not left reading as still running.
    """
    try:
        conv = conversation_store.load(job.conversation_id)
        # Only this job's own hold is released. A conversation that has been
        # deleted, already let go, or taken up by a later job is none of this
        # job's business — releasing that last one would unlock a composer with
        # a job genuinely running behind it.
        if conv is None or conv.active_job_id != job.id:
            return

        logger.error(
            "Job %s (%s) stopped without releasing its conversation; releasing it now.",
            job.id, job.action_id,
        )
        tracked = job_store.get(job.id)
        if tracked is not None and tracked.status == "running":
            job_store.set_status(job.id, "error", error="stopped without recording an outcome")

        try:
            conv.messages.append(_job_message(
                f"The {job.action_id} job stopped without being able to record what "
                "happened, so there is nothing to show for it here. Whoever looks "
                "after this installation can find the reason in the server's log. "
                "Anything it did manage to write is still on the server.",
                "job_error", job.id,
            ))
            conv.active_job_id = None
            conversation_store.save(conv)
            return
        except Exception:
            logger.error(
                "Job %s (%s): could not write the note saying it stopped; releasing "
                "the conversation on its own instead.",
                job.id, job.action_id, exc_info=True,
            )

        # Saying why is worth having, but giving the composer back is the point,
        # and the note is the part most likely to be what prevented it — a value
        # that will not write out, a conversation grown too large to save with
        # one more message on it. So the smaller thing is tried on its own,
        # reading the conversation again rather than reusing the copy whose
        # saving just failed.
        conv = conversation_store.load(job.conversation_id)
        if conv is None or conv.active_job_id != job.id:
            return
        conv.active_job_id = None
        conversation_store.save(conv)
    except Exception:
        # The last thing standing between a professor and a composer that never
        # unlocks. There is nothing further to try, so say so as loudly as
        # possible rather than raising into a thread nobody is watching.
        logger.error(
            "Job %s (%s): could not release its conversation. That conversation's "
            "composer will stay locked until the web interface is restarted.",
            job.id, job.action_id, exc_info=True,
        )


def _carry_out_job(
    plugin: Any,
    job: Job,
    fields: dict,
    professor: str,
    model: Optional[str],
    conversation_store: "ConversationStore",
    job_store: JobStore,
) -> None:
    """Run the plugin action and record what happened.

    Always called through ``_run_job()``, which makes sure the conversation is
    let go of even when this cannot manage it itself.
    """

    # UiAction.progress_verb is a plain string a plugin sets itself (e.g.
    # "Translating"), not derived by mechanically appending "ing" to the
    # action id — "translate".capitalize() + "ing" produces the misspelled
    # "Translateing", which is exactly the bug this replaced. Falls back to
    # "Processing" if the plugin's ui_action doesn't set one (or, in the
    # unlikely case getattr fails entirely, doesn't have one at all).
    progress_verb = getattr(getattr(plugin, "ui_action", None), "progress_verb", None) or "Processing"

    # Per-page/per-image messages (on_page_text below) only ever arrive with
    # a single worker — both translate's and transcribe's sequential-vs-
    # parallel split can't guarantee completion order once more than one
    # worker is running, so each silences its own per-item callback entirely
    # above 1 worker (see translation_service.py and image_handler.py). Tell
    # the professor that up front, once, rather than leaving them wondering
    # why nothing is streaming in for a job they can see is still running.
    # This check is plugin-agnostic (just reads the submitted "workers"
    # field, if any) so it applies to any current or future action that
    # declares one — not every plugin does (transcription's transcription_review
    # doesn't, for instance), which is a no-op here.
    try:
        workers_requested = int(str(fields.get("workers", "")).strip() or 1)
    except ValueError:
        workers_requested = 1
    if workers_requested > 1:
        _tell_conversation(
            conversation_store, job,
            "Live preview of each item is turned off while running with more than one "
            "worker. The progress bar below will still update normally, and the finished "
            "result will be here as soon as the job completes.",
            "job_notice",
        )

    def on_progress(done: int, total: int) -> None:
        _tell_conversation(
            conversation_store, job, f"{progress_verb}... {done} of {total} done.",
            "job_progress", progress_done=done, progress_total=total,
        )

    def on_page_text(page_number: int, text: str) -> None:
        # A plugin (currently just translate) that reports on_page_text
        # sends this once per page as soon as its translation finishes —
        # see plugins/translation/plugin.py's run_ui_action and
        # PageTextCallback's docstring in src/runtime/ui_action.py for why
        # this is a separate callback from on_progress rather than the same
        # one carrying more data (on_progress only ever passes two ints).
        _tell_conversation(
            conversation_store, job, text, "job_page", page_number=page_number,
        )

    # Inside the conversation the job was started from, so that what a job
    # produced sits with the conversation that asked for it and the documents
    # it was given, rather than in a separate tree keyed by job id where
    # nobody would think to look for it.
    #
    # Unless someone would rather it didn't. Passing no conversation puts the
    # file in the shared folder of job results instead — where it is still
    # found, because resolve_output_path() looks there for anything not in the
    # conversation's folder, so the link to download it goes on working either
    # way. What the choice decides is whether the file is part of the
    # conversation: whether it travels with it, and whether deleting the
    # conversation deletes it too.
    from src.settings import is_on
    output_dir = job_output_dir(
        professor, job.id,
        conversation_id=(
            job.conversation_id if is_on("keep_job_outputs", True) else None
        ),
    )

    # The scratch folder is this module's bookkeeping, not something a
    # plugin declared or should have to know about, so it doesn't travel
    # into the plugin's field values.
    plugin_fields = {k: v for k, v in fields.items() if not k.startswith("_")}

    try:
        result = plugin.run_ui_action(
            plugin_fields, professor, model, on_progress, str(output_dir),
            on_page_text=on_page_text,
        )
    except Exception as e:
        logger.error("Job %s (%s) failed: %s", job.id, job.action_id, e, exc_info=True)
        # A failed job usually wrote nothing, so it would otherwise leave an
        # empty folder behind for good. Anything it did manage to write is
        # kept — see discard_output_dir_if_empty().
        discard_output_dir_if_empty(output_dir)
        discard_scratch_dir(fields)
        job_store.set_status(job.id, "error", error=user_facing_error_text(e))
        _tell_conversation(
            conversation_store, job,
            f"The {job.action_id} job failed: {user_facing_error_text(e)}",
            "job_error", release=True,
        )
        return

    job_store.set_status(job.id, "done")
    discard_scratch_dir(fields)
    # A job can succeed without producing a file — a preview, or an action
    # whose whole result is the summary text. Nothing to keep the folder for
    # in that case.
    discard_output_dir_if_empty(output_dir)
    try:
        conv = conversation_store.load(job.conversation_id)
        if conv is not None:
            conv.messages.append(_job_message(
                result.summary, "job_result", job.id,
                output_filename=result.output_filename,
                output_path=result.output_path,
                # Same fields a chat turn's reply carries — reused here
                # (rather than left None) so the webui's existing "model ·
                # cost" meta line under an assistant bubble also shows up
                # for a finished job, letting a professor see whether e.g.
                # a translation's page-by-page calls used their full
                # response budget. None for a plugin that doesn't report
                # usage on its UiJobResult.
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                cost=result.cost,
            ))
            conv.active_job_id = None
            if conv.title == "New conversation":
                # No AI-generated title for a job-only conversation — unlike
                # chat's generate_title(), that would be a whole extra billed
                # API call just to name something the job's own summary
                # already describes in plain language.
                conv.title = result.summary.strip()[:60] or conv.title
            conversation_store.save(conv)
    except Exception as e:
        # The plugin's own work already finished successfully by this point
        # (run_ui_action returned a result) — this only covers a failure
        # while *recording* that result. Without this, an error here (a
        # disk hiccup, a permissions issue, anything) would propagate out of
        # this background thread silently: active_job_id would never get
        # cleared, no job_result would ever appear, and no job_error would
        # appear either, since that path only runs when run_ui_action itself
        # raises. The conversation would stay locked forever with nothing
        # to show for it and nothing in the logs pointing at why — exactly
        # the "results never showed up" symptom this closes off.
        logger.error(
            "Job %s (%s) succeeded but recording its result failed: %s",
            job.id, job.action_id, e, exc_info=True,
        )
        job_store.set_status(job.id, "error", error=f"Result recording failed: {e}")
        try:
            _tell_conversation(
                conversation_store, job,
                f"The {job.action_id} job finished, but saving its result to this "
                f"conversation failed ({e}). The output file may still exist on the "
                "server even though it isn't linked here.",
                "job_error", release=True,
            )
        except Exception:
            # Two independent save failures in a row — nothing more we can
            # safely do without risking further corruption. The conversation
            # stays locked, but this is now loud in the logs at least.
            logger.error(
                "Job %s (%s): also failed while trying to record that failure.",
                job.id, job.action_id, exc_info=True,
            )


def sweep_stale_jobs(professors: list[str], conversation_store_factory) -> int:
    """Clear any conversation left pointing at a job from before this process started.

    Called once, from ``create_app()`` at webui startup. Because
    ``JobStore`` is always empty at the start of a fresh process (see this
    module's docstring), *any* conversation whose ``active_job_id`` is set
    when this runs must be left over from a job that never got to finish
    — its background thread died along with the previous process. Without
    this sweep, that conversation's composer would stay locked forever,
    since nothing would ever clear the flag or supply a "done"/"error"
    message.

    Args:
        professors: Every professor's safe-name this installation knows about.
        conversation_store_factory: Called with one professor's safe name,
                                    returning a ``ConversationStore`` for
                                    them — a plain callable rather than the
                                    class directly, so tests can redirect
                                    storage without patching the class.

    Returns:
        How many conversations were found and cleared, for logging.
    """
    cleared = 0
    for professor in professors:
        store = conversation_store_factory(professor)
        for summary in store.list_conversations():
            conv = store.load(summary["id"])
            if conv is None or not conv.active_job_id:
                continue
            interrupted_job_id = conv.active_job_id
            conv.active_job_id = None
            conv.messages.append(_job_message(
                "This job was interrupted (the web server restarted while it was running) "
                "and did not finish. If you need the rest of it, start a new job — the page-range "
                "field lets you pick up from wherever this one left off.",
                "job_error", interrupted_job_id,
            ))
            store.save(conv)
            cleared += 1
    return cleared
