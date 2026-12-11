"""FastAPI application for the webui plugin: the browser-based chat interface.

Built by ``create_app()`` and started by ``run_server()``, both called from
``plugin.py``. One shared unlock gate, a professor switcher rather than
per-professor login, and the model/conversation/usage endpoints the
front-end in ``templates/chat.html`` calls.

This module is registered into ``sys.modules`` under the flat, dot-free name
``_pu_webui_app`` by ``plugin.py`` — not a real dotted package path — the
same trick used for its own two internal dependencies, ``auth.py`` and
``conversation.py`` (registered as ``_pu_webui_auth`` and
``_pu_webui_conversation``, imported below via a plain ``import
_pu_webui_auth`` style statement). This is deliberate, not an oversight: the
plugin loader in this project (``src/runtime/plugin_loader.py``) loads each
plugin's ``plugin.py`` as a module with a *fabricated* name
(``pu_plugin.<name>.plugin``) whose parent package never actually exists, so
literal relative imports (``from .auth import ...``) or deeper fabricated
dotted paths (``pu_plugin.webui.auth``) would fail the moment Python's real
import machinery tried to resolve their non-existent parent packages. A
flat, single-segment name has no parent to resolve — it's found directly in
``sys.modules``, which is exactly how every other plugin's *service* modules
already work (e.g. ``src.services.prompt_service``), just without also
needing a real package two levels up like ``src.services`` provides for
free. ``src.services.chat_service`` (this plugin's actual AI-calling code)
does use the normal dotted convention, since ``src.services`` genuinely
exists on disk and that's what lets ``SandboxProcessor`` find it.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import secrets
import shutil
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from dataclasses import asdict

from src import settings_store
from src.config import load_professor_config
from src.errors import CLIError
from src.max_tokens import read_max_tokens
from src.models import (
    get_model_max_output_tokens,
    model_company,
    model_endpoint,
    model_owner,
    model_accepts_sampling_params,
    model_supports_vision,
    models_in_reading_order,
    refresh_model_makers,
    resolve_model,
    response_cap,
    sync_endpoint_models,
)
from src.runtime.info_commands import list_optional_settings, setting_is_set
from src.services.api_config import credential_path_for_endpoint, endpoint_address_problem
from src.settings import (
    CHAT_ROLE,
    ENDPOINTS,
    PROMPT_MAX_TOKENS,
    PROMPT_TEMPERATURE,
    PROMPT_TOP_P,
    WEBUI_SESSION_COOKIE_NAME,
    is_on,
)
from src.paths import PACKAGE_ROOT
from src.tracking.token_tracker import TokenTracker

auth = sys.modules["_pu_webui_auth"]
file_picker = sys.modules["_pu_webui_file_picker"]
conversation = sys.modules["_pu_webui_conversation"]
attachments = sys.modules["_pu_webui_attachments"]
jobs = sys.modules["_pu_webui_jobs"]
export = sys.modules["_pu_webui_export"]
latex_render = sys.modules["_pu_webui_latex_render"]
branding = sys.modules["_pu_webui_branding"]
upgrade = sys.modules["_pu_webui_upgrade"]
stopping = sys.modules["_pu_webui_stopping"]
hostnames = sys.modules["_pu_webui_hostnames"]

_TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# One backend instance for the life of the process — see auth.get_configured_backend().
_auth_backend = auth.get_configured_backend()

# Tracks wrong unlock attempts per computer. Process-lifetime, like the
# backend above: a restart forgets them, which is fine because restarting
# means access to the machine itself.
_attempt_limiter = auth.AttemptLimiter()

# One JobStore for the life of the process, same lifetime reasoning as
# _auth_backend above — see jobs.py's module docstring for why this is
# deliberately in-memory only.
_job_store = jobs.JobStore()

# What the last look for a newer version found, and the lock to read and write
# it through. Looked for once when the server starts (see the end of
# create_app) and again whenever somebody presses Check, so that drawing the
# page costs nothing and nobody waits on the network to be told there is
# nothing to tell them.
_update_check = None
_update_check_lock = threading.Lock()
# Whether a look started by _look_for_an_update_in_the_background() is still
# going, so that asking again while one is under way does not start a second.
_update_look_under_way = False


def _remember_what_was_found(found) -> None:
    """Keep what a look for a newer version found, for the page to ask about."""
    global _update_check
    with _update_check_lock:
        _update_check = found


def _what_was_last_found():
    """Return what the last look found, or None if nothing has looked yet."""
    with _update_check_lock:
        return _update_check


def _look_for_an_update_in_the_background() -> None:
    """Start finding out whether a newer version has been published.

    On its own thread, because it reaches the network and the sandbox has to
    finish starting whether or not there is one. Nothing here can stop the
    server coming up: anything that goes wrong is written to the log, and the
    page simply has nothing to say about updates.

    Looked for once per start rather than on a timer. Restarting is how a
    newer version is arrived at in the first place, so every start is the
    natural moment to look again — including the restart at the end of an
    update, which is what confirms the update worked.
    """
    global _update_look_under_way
    with _update_check_lock:
        if _update_look_under_way:
            return
        _update_look_under_way = True

    def look() -> None:
        global _update_look_under_way
        try:
            _remember_what_was_found(upgrade.check_for_updates())
        except Exception as e:
            logging.warning("Could not look for a newer version: %s", e)
        finally:
            with _update_check_lock:
                _update_look_under_way = False

    threading.Thread(target=look, daemon=True,
                     name="look-for-a-newer-version").start()


def _it_was_about_somewhere_else(found) -> bool:
    """Return whether *found* describes a branch or version this copy has left.

    Somebody who switches branch, or pulls in a terminal, while the sandbox is
    running would otherwise go on being told what was true when it started —
    an update offered on a branch that is not main, or one already arrived.
    Only a difference that can actually be seen counts: when either position
    is unknown, the answer is left to stand.
    """
    if found is None or found.position is None:
        return False
    now = upgrade.where_this_copy_is()
    return now is not None and now != found.position

# Plugins are loaded once, lazily, on first use rather than at import time —
# this module is itself registered by plugins/webui/plugin.py *during* the
# CLI's own top-level load_plugins() call (see this file's own module
# docstring), so calling load_plugins() again here at import time would be
# reentrant while that outer scan is still iterating the same directory.
# Harmless (a plain read-only directory listing), but wasteful — deferring
# to first actual use means it only ever runs once, well after the CLI's
# own startup has fully finished.
_plugins_cache: dict | None = None


def _get_plugins() -> dict:
    """Return the command-name-to-plugin mapping, loading it once and caching it."""
    global _plugins_cache
    if _plugins_cache is None:
        from src.runtime import load_plugins
        plugins_dir = Path(__file__).resolve().parent.parent.parent.parent / "plugins"
        _plugins_cache = load_plugins(plugins_dir)
    return _plugins_cache

# Section order for the /settings page. On first run (no professors yet)
# getting a professor added is the blocking step, with usage-source sharing
# as a natural next thought for someone managing multiple installations;
# once at least one professor exists, install-wide settings (shared
# defaults, alternate endpoints) are what someone is more likely returning
# to tweak, so they lead instead.
#
# "What each conversation keeps" sits low on a first run — nothing has been
# kept yet — and near the top afterwards, because it is the one section here
# that is about a person's own work rather than about how the sandbox is set
# up, and it is the one they will come back to.
# Models sits next to endpoints in both, since the two are the same question —
# what this sandbox can send work to. It is late on a first run because adding
# one needs a professor's key, which on a first run doesn't exist yet.
#
# Preferences sits beside "what each conversation keeps": both are a person's own
# adjustments, which matter once the installation is working and not before.
#
# Updates sits last on a first run — a copy that was downloaded minutes ago has
# nothing to update — and near the front afterwards, because a waiting update
# is one of the few things that brings somebody to this page on purpose.
_SETTINGS_ORDER_FIRST_RUN = [
    "professors", "webui", "shared", "endpoints", "models", "folder", "preferences",
    "update",
]
_SETTINGS_ORDER_REPEAT = [
    "update", "folder", "preferences", "shared", "endpoints", "models",
    "professors", "webui",
]


def _development_spend(professor: str) -> dict | None:
    """What building this software with Claude Code has cost, if it is being counted.

    Whoever develops the sandbox may keep a running record of their own Claude
    Code use in ``.claude/hooks/token_ledger.py`` (a private folder that is not
    part of what is shared). When that record is there, its dollars are added
    to the spending figures so they show the whole bill. Everyone else has no
    such file, and gets None.

    Each ledger line names the person whose key paid for it (the ``_user`` in
    the gateway header), and only that person's lines are counted here.

    Args:
        professor: The netID whose spending is being shown.

    Returns:
        ``{"month": dollars, "all_time": dollars}``, or None when there is no
        record or it cannot be read — the figures then stay as they were.
    """
    script = PACKAGE_ROOT / ".claude" / "hooks" / "token_ledger.py"
    if not script.is_file():
        return None
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_pu_token_ledger", script)
        if spec is None or spec.loader is None:
            return None
        ledger = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ledger)
        prices_file = ledger.PRICES_FILE
        prices = json.loads(prices_file.read_text()) if prices_file.exists() else {}
        this_month = datetime.now().strftime("%Y-%m")
        month = total = 0.0
        who = ledger.netid_of(professor)
        for path in ledger.LEDGER_DIR.glob("*.jsonl"):
            for line in path.open():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if ledger.netid_of(row.get("user")) != who:
                    continue
                dollars = ledger.cost(row, prices)
                total += dollars
                if ledger.local_day(row.get("time")).startswith(this_month):
                    month += dollars
        return {"month": round(month, 4), "all_time": round(total, 4)}
    except Exception:
        logging.getLogger(__name__).warning("Could not read the development token ledger", exc_info=True)
        return None


class LatexBody(BaseModel):
    source: str


class ActiveProfessorBody(BaseModel):
    professor: str


class NewConversationBody(BaseModel):
    professor: str
    model: str | None = None


class ChatAttachmentBody(BaseModel):
    """A document or picture as returned by POST /api/attachments, sent back on the next chat turn.

    A document carries its extracted ``text`` and ``char_count``. A picture
    carries ``stored_as``, the name it was kept under in the conversation's
    folder; the server reads the picture from there rather than being sent it
    again.
    """

    kind: Literal["document", "image"] = "document"
    filename: str
    text: str = ""
    char_count: int | None = None
    stored_as: str | None = None


class ChatBody(BaseModel):
    professor: str
    conversation_id: str
    message: str
    model: str | None = None
    attachment: ChatAttachmentBody | None = None
    # Sampling overrides — None means "leave the conversation's current
    # value alone" (which itself may be None, meaning "use the model's
    # default"), the same one-sided-update pattern as `model` just above.
    # There's no separate "clear this override" signal yet; a professor
    # clears one by re-opening the options popover and blanking the field,
    # which the front end sends as an explicit None.
    temperature: float | None = None
    top_p: float | None = None
    # A number of tokens, or "max" for the longest answer the model can give.
    max_tokens: int | str | None = None
    # Standing instructions for this conversation. Applied on the same
    # one-sided terms as the three above: whatever the options panel is
    # showing is what gets stored, so blanking the box clears it.
    system_prompt: str | None = None


class RenameConversationBody(BaseModel):
    professor: str
    title: str


class AddProfessorBody(BaseModel):
    netid: str
    name: str
    key: str
    backup_key: str | None = None


class ProfessorKeyBody(BaseModel):
    key: str


class ProfessorBackupKeyBody(BaseModel):
    backup_key: str | None = None


class PassphraseBody(BaseModel):
    passphrase: str
    confirm: str


class SharedDraftBody(BaseModel):
    """The settings someone ticked in the guided editor.

    ``chosen`` maps a section to the settings to write live in it, each value as
    the TOML text the person typed (``0.2``, ``"developer"``, ``["gpt-4o"]``).
    Kept as text rather than parsed here so what they wrote is what gets
    checked, and a value TOML can't express is refused with their own input
    quoted back at them.
    """

    chosen: dict = {}


class PreferenceBody(BaseModel):
    """One setting, and the value somebody chose for it in their own preferences.

    ``value`` is whatever the form held: true or false for an on/off setting, a
    list for a list, and the text in the box for everything else. Checking it is
    left to ``check_value()`` in ``src/preferences_editor.py``, so the form and
    the loader can't disagree about what is acceptable.
    """

    section: str
    key: str
    value: Any = None


class FolderChoicesBody(BaseModel):
    """Which of the two "keep this" boxes were ticked.

    Each is left out rather than sent as False when it isn't being changed, so
    that a page showing one box can save it without having an opinion about the
    other — which is why they are ``None`` by default and not ``False``.
    """

    keep_supplied_documents: Optional[bool] = None
    keep_job_outputs: Optional[bool] = None


class SettingValueBody(BaseModel):
    path: str
    value: str


class GenerateValueBody(BaseModel):
    path: str


def _move_their_work(netid: str, was) -> dict:
    """Move somebody's work after the folder it belongs in has been changed.

    Args:
        netid: Whose work.
        was: The folder their work was written to before the change, or
             ``None`` if it was kept here.

    Returns:
        What to add to the answer: a sentence for the person, and the detail
        of anything that could not be moved. Nothing at all when nothing
        moved, so the ordinary case says nothing.
    """
    from src.tracking.relocate import move_a_persons_work

    moved = move_a_persons_work(netid, was,
                                settings_store.get_shared_write_source(netid))
    if not moved and not moved.left_behind:
        return {}
    return {"moved": moved.summary(), "left_behind": moved.left_behind}


class InstallPluginBody(BaseModel):
    repository: str
    folder: str


class UndoUpdateBody(BaseModel):
    # The version to go back to, as the update that stopped partway reported
    # it. Taken from the page rather than remembered here so that a browser
    # left open across a restart cannot undo something it no longer knows
    # anything about.
    was: str


class SourceBody(BaseModel):
    netid: str
    path: str
    mode: str = "read-only"


class PickPathBody(BaseModel):
    kind: str = "folder"
    start: str | None = None
    prompt: str = "Choose a folder"


class AdjustUsageBody(BaseModel):
    professor: str
    # What the month really cost, in dollars, as the bill states it.
    stated_total: float
    # Which month, as YYYY-MM. Empty means the current one.
    month: str = ""
    # Where the figure came from, kept with the adjustment.
    note: str = ""


class AddModelBody(BaseModel):
    # 'provider/model-name', the same form the -m flag takes.
    provider_model: str
    # Whose API key the tests are billed to. A few tokens in total.
    professor: str


def _provider_model_name(body: AddModelBody) -> str:
    """Return the model name the settings page asked to add, or raise a 400 error if it names no provider.

    Args:
        body: What the browser sent when asking to add a model.

    Returns:
        The name with surrounding spaces removed, e.g. ``'openai/gpt-5.2'``.
    """
    name = body.provider_model.strip()
    if "/" not in name:
        raise HTTPException(
            400,
            "A model is named as its provider and then the model, separated by a "
            "slash — for example openai/gpt-5.2 or anthropic/claude-opus-4-8.",
        )
    return name


class TestModelBody(BaseModel):
    professor: str


# Dotted paths the /settings page may write directly via the generic
# value/generate/unset endpoints. webui.passphrase_hash is deliberately
# excluded — a passphrase must only ever be written pre-hashed, through the
# dedicated /api/settings/passphrase endpoint, never as a raw string via the
# generic one.
def _directly_editable_paths() -> set[str]:
    return {
        field.key for field in list_optional_settings()
        if field.key != "webui.passphrase_hash"
    }


def _any_models() -> bool:
    """Say whether any model has been set up yet.

    A freshly set-up copy has none — which models exist depends on the
    institution's AI sandbox rather than on this software, so none are shipped.
    An empty catalog is an ordinary state here, not a fault, which is why this
    answers False rather than letting the error out.
    """
    from src.models import load_model_catalog

    try:
        return bool(load_model_catalog()["models"])
    except Exception:
        return False


def _sse(event: dict) -> str:
    """Write one event in the shape a browser's EventSource reads.

    Args:
        event: What to send. Anything JSON can carry.

    Returns:
        The event as a line of text, ending in the blank line that tells the
        browser one event has finished and the next has not started.
    """
    return f"data: {json.dumps(event)}\n\n"


def _sse_response(events) -> StreamingResponse:
    """Answer with a stream of events, sent to the browser as each one is ready.

    Args:
        events: Something that hands over the events one at a time, each
                already written by ``_sse()``. A plain generator runs in a
                thread of its own, so it may wait on slow work without holding
                up any other request.

    Returns:
        The answer to give the browser.
    """
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        # Telling anything between here and the browser to pass each event on
        # at once rather than saving them up. X-Accel-Buffering only matters if
        # this ever runs behind nginx or another buffering reverse proxy (it
        # doesn't today, as a local single-user tool) — harmless to set
        # regardless.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _conversation_max_tokens(value: int | str | None) -> int | str | None:
    """Check the response length sent for a conversation and put it the way it is kept.

    Args:
        value: What the options panel sent: a number, the word "max" in any
               capitals, or ``None`` for nothing chosen.

    Returns:
        The number, ``"max"``, or ``None``.

    Raises:
        HTTPException: 400 if it is none of those, with a message saying what
                       is allowed.
    """
    if value is None:
        return None
    try:
        chosen = read_max_tokens(value)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    return chosen if isinstance(chosen, int) else str(chosen)


def _as_the_catalog_knows_it(model: str) -> str:
    """Return a model's name as the catalog files it, given any way of writing it.

    A model can be named to the sandbox as its provider and then the model —
    ``anthropic/claude-fable-5`` — which is how one is added, and which goes
    on working in the model box afterwards. The catalog files it under the
    second half alone, and every reply comes back under that half too, so a
    conversation started under the longer name looks like a different model
    from every other conversation with the same one.

    Args:
        model: The name as it was given, in any of these forms.

    Returns:
        The catalog's own name for it. A name with no provider in front is
        returned unchanged, and so is one this catalog does not hold — that
        is somebody's own spelling and not ours to rewrite. A model on one of
        this installation's own endpoints (``della:alibaba/qwen35``) is left
        alone as well: the whole string is its name there.
    """
    if "/" not in model or ":" in model:
        return model
    without_provider = model.split("/", 1)[1]
    return without_provider if without_provider in _catalog_model_names() else model


def _catalog_model_names() -> set:
    """Every model the catalog currently holds, by the name it is filed under.

    Used to tell an already-added model from a new one before spending
    anything finding out. A catalog that cannot be read counts as holding
    nothing, which errs towards doing the work rather than skipping it.

    Returns:
        The model names (e.g. ``{'gpt-4o', 'claude-opus-4-8'}``), or an empty
        set if the catalog is missing or unreadable.
    """
    from src.models import load_model_catalog

    try:
        return set(load_model_catalog().get("models", {}))
    except Exception:
        return set()


def _capability_summary(model: str) -> dict:
    """Describe what one model can do, in terms the settings page can show.

    Args:
        model: The model's name as the catalog holds it.

    Returns:
        What the page needs to render one row: whether it can read images,
        what it is known to refuse, and whether anyone has ever found out.
    """
    from src.models import load_model_catalog, model_preferences, model_rejected_fields

    rejects = model_rejected_fields(model)
    prefers = model_preferences(model)
    try:
        entry = load_model_catalog()["models"].get(model, {})
    except Exception:
        entry = {}
    return {
        "supports_vision": model_supports_vision(model),
        # Sorted so the row doesn't reshuffle between page loads.
        "refuses": sorted(rejects),
        "prefers": prefers,
        # A model nobody has tested looks exactly like one tested and found
        # unable to read images. The page has to tell those apart, because the
        # first is a job to do and the second is simply a fact about the model.
        # Taken from when it was last tested rather than inferred from what was
        # found, since a model can be tested and turn out to have no quirks at
        # all — which would otherwise read as never having been asked.
        "tested": bool(isinstance(entry, dict) and entry.get("last_tested")),
        "last_tested": entry.get("last_tested") if isinstance(entry, dict) else None,
    }


def _bring_model_lists_up_to_date() -> None:
    """Ask what a list of models needs asking before it is drawn.

    Which models this installation's own endpoints run, so one newly loaded on
    a cluster is listed without anyone adding it; and, at most once a month,
    OpenRouter's list of who makes which models, so each one is grouped under
    its company (see ``src/models/makers.py``). Both may go over the network,
    so this belongs in a worker thread.
    """
    sync_endpoint_models()
    refresh_model_makers()


def _models_with_capabilities() -> list[dict]:
    """List every catalog model with its price and what it can do.

    Returns:
        One entry per model, or an empty list if there is no catalog yet —
        which is an ordinary state on a copy that hasn't been set up, and not
        a reason for the settings page to fail to load.
    """
    from src.models import get_model_pricing

    try:
        names = models_in_reading_order()
    except (FileNotFoundError, ValueError):
        return []

    models = []
    for name in names:
        try:
            pricing = get_model_pricing(name)
        except Exception:
            # A hand-edited entry can be missing its price. That is a reason to
            # show the model without one, not to fail the whole list.
            pricing = {}
        models.append({
            "name": name,
            "owner": model_owner(name),
            "input": pricing.get("input"),
            "output": pricing.get("output"),
            **_capability_summary(name),
        })
    return models


def _settings_snapshot() -> dict:
    """Build the full payload the /settings page renders from.

    Recomputed on every request rather than cached — this data changes
    exactly when someone submits one of the forms on this same page, and
    there's no meaningful volume of traffic here to make caching worth the
    staleness risk.
    """
    professors = load_professor_config()
    has_professors = bool(professors)

    # setting_is_set(), not settings_store.get_value(): an endpoint's credential
    # may sit beside the rest of that endpoint's settings rather than in
    # settings.toml, and asking only about settings.toml showed a working
    # endpoint as having no credential at all.
    field_status = {
        field.key: setting_is_set(field.key)
        for field in list_optional_settings()
    }

    endpoints = []
    for api_name, raw in ENDPOINTS.items():
        cred_path = credential_path_for_endpoint(api_name)
        endpoints.append({
            "name": api_name,
            "display_name": raw.get("name", api_name),
            "base_url": raw.get("base_url", ""),
            # Same default as load_api_config(): true unless said otherwise.
            # A second, different default here would have this page describing
            # endpoints differently from the way they actually behave.
            "openai_compatible": bool(raw.get("openai_compatible", True)),
            "default_model": raw.get("default_model"),
            "timeout": raw.get("timeout", 30),
            # What is wrong with its address, if it is a recognisable mistake,
            # so the page says so before anyone tries it and gets only a 404.
            "address_problem": endpoint_address_problem(api_name, raw.get("base_url", "")),
            "credential_path": cred_path,
            "key_set": field_status.get(cred_path, False),
        })

    # Keyed by netID, so each person's row can show their own folder without
    # searching a list for themselves.
    usage_folders = {
        (s.professor or "").lower(): {"path": s.path, "mode": s.mode}
        for s in settings_store.get_configured_sources() if s.professor
    }

    return {
        "has_professors": has_professors,
        # Which of the two blocking steps are still to do, so the page can
        # open on the one that needs doing rather than always the first.
        "has_models": _any_models(),
        "order": _SETTINGS_ORDER_FIRST_RUN if not has_professors else _SETTINGS_ORDER_REPEAT,
        # Whether to draw the "Browse…" buttons at all. A computer with no
        # file chooser the sandbox can open gets typeable boxes and no
        # button, rather than a button that does nothing when pressed.
        "can_browse": file_picker.available(),
        "professors": [
            {
                "netid": netid,
                "name": prof["name"],
                "has_key": bool(prof.get("key")),
                "has_backup_key": bool(prof.get("backup_key")),
                "usage": usage_folders.get(netid.lower()),
            }
            for netid, prof in professors.items()
        ],
        "webui": {
            "passphrase_configured": bool(settings_store.get_value("webui.passphrase_hash")),
            "session_secret_set": field_status.get("webui.session_secret", False),
        },
        "shared": {
            "shared_settings_path": settings_store.get_value("shared_settings.path"),
            "endpoints": endpoints,
        },
        "source_id": settings_store.get_source_id(),
        # Which version this copy is. None when it cannot be told — a copy
        # downloaded as a ZIP file rather than fetched with git, or a computer
        # without a usable git — and the update card reads that as "there is
        # nothing to say here" rather than as an error. package_version()
        # never raises, for that reason.
        "version": _version_of_this_copy(),
    }


def _version_of_this_copy() -> Optional[dict]:
    """Return which version this copy of the sandbox is, ready to send.

    Returns:
        The version as plain values the page can read, or None if this copy
        cannot say which version it is.
    """
    found = upgrade.package_version()
    return asdict(found) if found is not None else None


def _validated_professor(netid: str | None) -> str:
    """Confirm *netid* is a professor configured in .env, or raise a 400 error.

    Every route that accepts a professor name from the browser calls this
    first — the value ends up in file paths (usage data, conversation
    storage), so it must be one of the professors this installation actually
    knows about, not arbitrary user input.
    """
    professors = load_professor_config()
    if not netid or netid not in professors:
        raise HTTPException(400, f"Unknown professor '{netid}'.")
    return netid


def _reason_not_to_stop() -> Optional[str]:
    """Say why stopping the sandbox right now would lose something, or None if it wouldn't.

    Asked by the Quit button and by the launcher alike. A translation or
    transcription in progress is kept in memory only, and so is an update
    half-applied, so stopping during either throws the work away.
    """
    if _job_store.running():
        return ("Something is still being worked on. Quitting now would throw "
                "it away — it is kept in memory only and cannot be picked up "
                "again. Wait for it to finish, then quit.")
    if upgrade.an_update_is_running():
        return "An update is running. Wait for it to finish, then quit."
    return None


# What somebody starting a job is told once a restart is on its way.
_ABOUT_TO_RESTART = (
    "The sandbox is about to restart to start using new program code. Wait "
    "for it to come back, then start this again."
)


def _close_for_a_restart() -> None:
    """Stop new jobs starting, ahead of a restart, or say why it can't happen now.

    A job lives only in this process's memory, so a restart doesn't pause one
    — it destroys it. Closing the job store first, rather than only checking
    it, is what keeps a job from starting in between the check and the
    restart, which for an update can be a quarter of an hour.

    Raises:
        HTTPException: 409 if an update or a job is running, or if an install
            already has a restart on its way.
    """
    # Asked first only so the refusal can say which it is: a running update
    # has closed the store too, so the close below would refuse it anyway.
    if upgrade.an_update_is_running():
        raise HTTPException(409, (
            "An update is already running, perhaps from another window. Wait "
            "for it to finish."
        ))
    if _job_store.close(_ABOUT_TO_RESTART):
        return
    if _job_store.running():
        raise HTTPException(409, (
            "Something is still being worked on. This restarts the sandbox, "
            "which would throw that away — it is kept in memory only and "
            "cannot be picked up again. Wait for it to finish."
        ))
    raise HTTPException(409, (
        "The sandbox is already being updated, or is about to restart after "
        "something was installed. Wait for that to finish."
    ))


@contextmanager
def _reopen_if_this_fails():
    """Take jobs again if the work inside goes wrong, since no restart will follow.

    For the work between ``_close_for_a_restart()`` and ``_restart_soon()``.
    Without it a failed install or update would leave the sandbox turning
    every job away until somebody restarted it by hand.
    """
    try:
        yield
    except BaseException:
        _job_store.reopen()
        raise


def _restart_soon(seconds: float) -> None:
    """Restart into the new code after *seconds*, so the answer already sent gets there first.

    The pause is what lets the browser hear that a restart is coming, and so
    start waiting for the sandbox to come back, before there is nothing
    listening.
    """
    threading.Timer(seconds, _restart_into_the_new_code).start()


def _require_unlocked(request: Request) -> None:
    """Raise a 401 error unless this browser session has already unlocked the app."""
    if not request.session.get("unlocked"):
        raise HTTPException(401, "Not unlocked.")


def _load_conversation(professor: str, conversation_id: str):
    """Return one of this professor's conversations and the store it came from, or raise a 404 error.

    Call it after the request has been checked — ``_require_unlocked()`` and
    ``_validated_professor()`` — since it trusts *professor* as given.

    Args:
        professor: The professor's netID, already validated.
        conversation_id: The conversation the browser asked about.

    Returns:
        A ``(store, conversation)`` pair: the store, so the caller can save
        the conversation again or find its folder, and the conversation itself.
    """
    store = conversation.ConversationStore(professor)
    conv = store.load(conversation_id)
    if conv is None:
        raise HTTPException(404, "Conversation not found.")
    return store, conv


# Addresses that mean the browser asking is on this same computer.
_SAME_COMPUTER = frozenset({"127.0.0.1", "::1", "localhost"})

# How long to wait before replacing this process, in each of the two places
# that do it. Long enough for the answer already sent to reach the browser, so
# it knows to start waiting for the sandbox to come back. The update's wait is
# the longer of the two because its answer is a stream, which has to arrive
# and then be seen to have ended.
_RESTART_AFTER_AN_INSTALL_SECONDS = 0.5
_RESTART_AFTER_AN_UPDATE_SECONDS = 1.0

# How long a finished update waits for the browser to have been told, before
# restarting anyway. A browser closed partway never will be, and the update it
# asked for still has to be finished — see api_apply_update.
_WAIT_FOR_THE_BROWSER_SECONDS = 30


def _require_same_computer(request: Request) -> None:
    """Raise a 403 error unless the browser making this request is on this computer.

    Only the file chooser needs this, and it needs it because of what it
    does: a window opens on the screen of whoever is running the server. If
    the browser is somewhere else — the sandbox started with ``--host
    0.0.0.0`` and reached from an iPad — then a "Browse…" button there would
    pop a window on someone else's desk and hand back a folder from a
    computer the person clicking has never seen. That isn't a browse button;
    it's a way of reading someone else's disk. So the button is refused
    rather than made to work.
    """
    client = request.client.host if request.client else None
    if client not in _SAME_COMPUTER:
        raise HTTPException(
            403,
            "The Browse button only works in a browser on the same computer as "
            "the sandbox. Type the path instead.",
        )


def _require_installing_from_this_computer(request: Request) -> None:
    """Raise a 403 error unless the browser asking is on this computer.

    Shares its test with ``_require_same_computer()`` above and says something
    different, because the reason is different. That one is about a window
    opening on somebody else's screen. This one is about what installing a
    plugin *is*: new program code placed on the computer running the sandbox
    and then run as part of it, with the API keys.

    A passphrase says somebody may use this sandbox. It does not say they may
    add code to the machine it runs on, and those are not the same permission
    — so this is refused across a network however good the passphrase is.
    Anybody genuinely administering an installation remotely has the command
    line, which is the honest way to do it.
    """
    client = request.client.host if request.client else None
    if client not in _SAME_COMPUTER:
        raise HTTPException(
            403,
            "A plugin can only be installed from a browser on the same computer "
            "as the sandbox. Installing one puts new program code on that "
            "computer and runs it with your API keys, which is not something "
            "this interface will do on behalf of another machine.",
        )


def _require_updating_from_this_computer(request: Request) -> None:
    """Raise a 403 error unless the browser asking is on this computer.

    The third of these, and here for the same reason as the one above it:
    updating replaces the sandbox's own program code and then runs it, with
    the API keys. A passphrase says somebody may use this sandbox; it does not
    say they may replace what it is.

    It guards looking as well as updating, not only the update itself. Showing
    somebody a newer version they are not allowed to install would be telling
    them about a button that is not there.
    """
    client = request.client.host if request.client else None
    if client not in _SAME_COMPUTER:
        raise HTTPException(
            403,
            "The sandbox can only be updated from a browser on the same "
            "computer it is running on. An update replaces the sandbox's own "
            "program code, which is not something this interface will do on "
            "behalf of another machine. From a terminal on that computer, "
            "`git pull` does the same thing.",
        )


def _keep_supplied_document(
    professor: str, conversation_id: str, filename: str, data: bytes
) -> str | None:
    """Put a copy of a supplied document in its conversation's folder, if asked to.

    The text is read out of a document and kept in the conversation whatever
    this does; what this decides is whether the document *itself* is kept too,
    so that a conversation's folder holds the things it was given and not only
    what was read from them. Off unless someone turns it on — see
    ``keep_supplied_documents`` in the webui settings.

    Args:
        professor: Whose conversation this is, already validated.
        conversation_id: The conversation the document was supplied to. Empty
                         when the browser didn't say, in which case there is no
                         folder to put it in and nothing is kept.
        filename: The name the document was uploaded under.
        data: The document itself.

    Returns:
        The name it was saved under, or ``None`` if nothing was saved. A name
        already in use gets a number added rather than being overwritten:
        supplying two different documents that happen to share a name is
        ordinary, and losing the first one silently would not be.
    """
    if not is_on("keep_supplied_documents", False):
        return None
    return _file_into_conversation(professor, conversation_id, filename, data)


def _pictures_for(store, conv):
    """Return how to read this conversation's kept pictures for the model, or ``None`` if it can't see them.

    Handed to ``Conversation.api_messages()``. ``None`` when the
    conversation's model can't read images — one switched to mid-conversation,
    say — so each earlier picture is replaced by a sentence saying it was
    there, rather than being sent and refused.

    Args:
        store: The conversation's store, which knows where its folder is.
        conv: The conversation.

    Returns:
        A function from a picture's ``stored_as`` name to its data URL (or
        ``None`` if the file has gone), or ``None``.
    """
    if not model_supports_vision(conv.model):
        return None
    folder = store.attachments_dir(conv.id)

    def read(stored_as: str) -> str | None:
        path = folder / os.path.basename(stored_as)
        try:
            return attachments.image_data_url(path)
        except OSError:
            return None

    return read


def _file_into_conversation(
    professor: str, conversation_id: str, filename: str, data: bytes
) -> str | None:
    """Save a file into a conversation's ``attachments`` folder.

    Used for a supplied document when ``keep_supplied_documents`` is on, and
    always for a picture attached to a chat message, which the conversation
    cannot do without: it is sent to the model again on every later turn.

    Args:
        professor: Whose conversation this is, already validated.
        conversation_id: The conversation it belongs to. Empty, malformed or
                         not found means there is no folder to put it in.
        filename: The name to save it under, as the browser gave it.
        data: The file itself.

    Returns:
        The name it was saved under, or ``None`` if it couldn't be saved. A
        name already in use gets a number added rather than being overwritten.
    """
    if not conversation_id:
        return None
    store = conversation.ConversationStore(professor)
    try:
        folder = store.attachments_dir(conversation_id)
    except ValueError:
        return None
    if store.load(conversation_id) is None:
        return None
    # basename() because the name comes from the browser: it is the one part of
    # this path not built from something already checked.
    name = os.path.basename(filename) or "document"
    folder.mkdir(parents=True, exist_ok=True)
    stem, suffix = os.path.splitext(name)
    candidate, n = name, 2
    while (folder / candidate).exists():
        candidate, n = f"{stem} ({n}){suffix}", n + 1
    try:
        (folder / candidate).write_bytes(data)
    except OSError as e:
        # For a document, one that could not be filed away is a disappointment,
        # not a reason to lose the answer about to be given about it. A picture's
        # caller says so to the person instead, since it cannot go without one.
        logging.warning("Could not keep %s with conversation %s: %s", name, conversation_id, e)
        return None
    return candidate


def _chat_error_message(error: Exception) -> str:
    """Turn an exception from a chat turn into something safe to show in the browser.

    Two kinds of thing can go wrong during a chat turn, and they deserve
    different treatment:

    * Problems the professor can do something about — the model isn't
      available to them, the rate limit was hit, the API key was rejected.
      These are raised as ``CLIError`` precisely because their wording is
      meant to be read by the person using the tool (see
      ``src/services/api_errors.py``), so they're shown as-is.

    * Everything else: a bug, a broken configuration file, an unexpected
      response shape. The raw text of these is written for whoever maintains
      the installation, not for a professor, and it can quote back internal
      details such as file paths or the metadata a provider attached to its
      error. Those get a short, plain reply instead.

    Either way the full error and its traceback are written to the server log.
    Unrecognised errors are given a short reference code that appears both in the log line
    and in the browser message, so a professor can quote it and the person
    helping them can find the exact traceback.

    Args:
        error: Whatever the chat turn raised.

    Returns:
        The message to send to the browser.
    """
    if isinstance(error, CLIError):
        logging.warning("Chat turn failed with a user-facing error: %s", error)
        return jobs.user_facing_error_text(error)

    reference = uuid.uuid4().hex[:8]
    logging.exception("Chat turn failed unexpectedly [ref %s]", reference)
    # Named, rather than called "the server log". The reference code is only
    # worth quoting if the person receiving it can find the traceback, and
    # "the server log" does not say where that is.
    try:
        where = f"in {log_file_path()}"
    except Exception:
        where = "in the sandbox's log"
    return (
        "Something went wrong on the server while answering — this is a fault in "
        "the sandbox, not something you did. Please try again. If it keeps "
        f"happening, quote reference {reference} to whoever looks after this "
        f"installation; searching for it {where} will show them what happened."
    )


def create_app(host: str = "127.0.0.1") -> FastAPI:
    """Build and configure the FastAPI application for the local web interface.

    Called once by ``run_server()``. Kept as a separate function (rather
    than a module-level ``app = FastAPI()``) so tests can build a fresh app
    instance without starting a real server.

    Args:
        host: The address the server will listen on. While that is this
              computer's own, requests naming any other address are refused
              — see ``hostnames.py``.
    """
    app = FastAPI(title="Princeton University AI Sandbox")

    # A random secret is fine for this session-cookie's purpose (signing,
    # not encrypting) — worst case on restart is everyone has to unlock
    # again. Set webui.session_secret in settings.toml (via
    # `python main.py webui set-session-secret`) to keep
    # sessions alive across restarts instead.
    secret = settings_store.get_value("webui.session_secret") or secrets.token_hex(32)
    app.add_middleware(
        SessionMiddleware, secret_key=secret, session_cookie=WEBUI_SESSION_COOKIE_NAME
    )
    # Added last, so it is the first thing every request meets.
    hostnames.answer_only_to_this_computer(app, host)

    branding.add_favicon_route(app)
    stopping.add_stop_route(app, _reason_not_to_stop)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        if not request.session.get("unlocked"):
            return templates.TemplateResponse(request, "unlock.html", {"error": None})
        if not load_professor_config() or not _any_models():
            # Nothing to chat with yet — send a first-time visitor straight
            # to setup instead of an empty, broken-looking chat screen.
            #
            # Models count as much as people do. A professor with no models
            # gets a chat window that looks ready and fails on the first
            # message, because there is nothing to send it to; the settings
            # page can at least say what is missing before anything is typed.
            return RedirectResponse("/settings", status_code=303)
        return templates.TemplateResponse(
            request, "chat.html",
            # Whether to offer "Open this conversation's folder" at all. A
            # computer with no file browser to open gets no menu item, rather
            # than one that does nothing when pressed.
            {
                "can_reveal": file_picker.can_reveal(),
                # The kinds of document and picture the + button beside the
                # message box offers, taken from what attachments.py accepts,
                # so the file chooser never suggests one that would be refused.
                # Pictures are listed apart as well, so the page can say
                # straight away when the chosen model cannot read them.
                "attachment_extensions": (list(attachments.SUPPORTED_EXTENSIONS)
                                          + list(attachments.SUPPORTED_IMAGE_EXTENSIONS)),
                "image_extensions": list(attachments.SUPPORTED_IMAGE_EXTENSIONS),
                # The actual numbers a message is sent with when a conversation
                # sets none of its own. Shown rather than described, because
                # "the model's default" names no value and is not even true —
                # the sandbox always sends these.
                "default_sampling": {
                    "temperature": PROMPT_TEMPERATURE,
                    "top_p": PROMPT_TOP_P,
                    # "max" shown as the word; the model's own figure is
                    # max_response_tokens in /api/models.
                    "max_tokens": str(PROMPT_MAX_TOKENS),
                },
            },
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        if not request.session.get("unlocked"):
            return templates.TemplateResponse(request, "unlock.html", {"error": None})
        return templates.TemplateResponse(request, "settings.html")

    @app.get("/shared-settings", response_class=HTMLResponse)
    async def shared_settings_page(request: Request):
        """The guided editor for whoever looks after a group's shared settings."""
        if not request.session.get("unlocked"):
            return templates.TemplateResponse(request, "unlock.html", {"error": None})
        return templates.TemplateResponse(request, "shared_settings.html")

    @app.post("/unlock")
    async def unlock(request: Request):
        # Repeated wrong guesses from one computer are slowed down, so the
        # passphrase can't simply be worked through one attempt at a time —
        # see AttemptLimiter in auth.py. Checked before the passphrase itself
        # so that a computer in its cooling-off period learns nothing about
        # whether its latest guess was right.
        wait = _attempt_limiter.seconds_remaining(request)
        if wait > 0:
            return templates.TemplateResponse(
                request,
                "unlock.html",
                {"error": f"Too many incorrect attempts. Please wait {wait} seconds and try again."},
                status_code=429,
            )
        ok = await _auth_backend.authenticate(request)
        if ok:
            _attempt_limiter.record_success(request)
            request.session["unlocked"] = True
            return RedirectResponse("/", status_code=303)
        _attempt_limiter.record_failure(request)
        logging.warning(
            "Failed webui unlock attempt from %s.",
            getattr(getattr(request, "client", None), "host", "unknown"),
        )
        return templates.TemplateResponse(
            request,
            "unlock.html",
            {"error": "Incorrect passphrase."},
            status_code=401,
        )

    @app.post("/quit")
    async def quit_sandbox(request: Request):
        """Stop the sandbox, from the Quit button.

        The sandbox usually runs with no window of its own — started from its
        icon — so this button is the way to stop it. The session is cleared as
        well, so a browser tab left open can't carry on where it was if the
        sandbox is started again with the same session secret.
        """
        _require_unlocked(request)
        reason = _reason_not_to_stop()
        if reason:
            raise HTTPException(409, reason)
        request.session.clear()
        stopping.stop_soon(app)
        return JSONResponse({"ok": True})

    @app.post("/api/restart")
    def api_restart(request: Request):
        """Restart the sandbox, from the button offered after a preference is saved.

        A restart is what makes a changed preference take effect. Refused while
        something is being worked on, because that work lives only in memory
        and a restart would throw it away.
        """
        _require_unlocked(request)
        _close_for_a_restart()
        _restart_soon(_RESTART_AFTER_AN_INSTALL_SECONDS)
        return {"restarting": True}

    @app.get("/api/professors")
    async def api_professors(request: Request):
        _require_unlocked(request)
        professors = load_professor_config()
        active = request.session.get("active_professor")
        if active not in professors:
            active = next(iter(professors), None)
            if active:
                request.session["active_professor"] = active
        return {
            "professors": [{"netid": k, "name": v["name"]} for k, v in professors.items()],
            "active": active,
        }

    @app.post("/api/latex/render")
    async def api_latex_render(request: Request, body: LatexBody):
        """Draws a complete LaTeX document the model wrote, if a TeX program is installed."""
        _require_unlocked(request)
        return await run_in_threadpool(latex_render.render, body.source)

    @app.post("/api/active-professor")
    async def api_set_active_professor(request: Request, body: ActiveProfessorBody):
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        request.session["active_professor"] = professor
        return {"ok": True}

    # ── Settings page ────────────────────────────────────────────────────────
    # Everything below backs /settings — professors, this plugin's own
    # secrets, the shared-settings pointer and alternate-endpoint
    # credentials, and external usage-data sources. See docs/configuration.md
    # for what each of these means; this is just a browser front-end over
    # the same src/settings_store.py the `env`/`usage sources` CLI commands
    # already use.

    @app.get("/api/settings")
    async def api_settings(request: Request):
        _require_unlocked(request)
        settings = _settings_snapshot()
        # Worked out here rather than inside _settings_snapshot(), which has no
        # request to look at. The update card draws itself only when this is
        # true, the same way the Browse buttons appear only on a computer with
        # a file chooser the sandbox can open.
        client = request.client.host if request.client else None
        settings["same_computer"] = client in _SAME_COMPUTER
        return settings

    # Deliberately not `async`: opening the chooser waits for a person to
    # finish looking through their files, and FastAPI gives an ordinary
    # function its own thread to do that on. Written as `async` it would
    # hold up every other request in the browser until the window was
    # answered.
    @app.post("/api/pick-path")
    def api_pick_path(request: Request, body: PickPathBody):
        """Open this computer's file chooser and report back what was picked."""
        _require_unlocked(request)
        _require_same_computer(request)
        try:
            chosen = file_picker.choose(
                kind=body.kind, start=body.start, prompt=body.prompt
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except file_picker.PickerUnavailable as e:
            raise HTTPException(503, str(e)) from e
        # No path and no error means the window was closed without choosing,
        # which is an answer in itself — the page leaves the box alone.
        return {"path": str(chosen) if chosen else None, "cancelled": chosen is None}

    @app.post("/api/settings/professors")
    async def api_add_professor(request: Request, body: AddProfessorBody):
        _require_unlocked(request)
        try:
            netid = settings_store.add_professor(body.netid, body.name, body.key, body.backup_key)
        except (ValueError, CLIError) as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "netid": netid}

    @app.delete("/api/settings/professors/{netid}")
    async def api_remove_professor(request: Request, netid: str):
        _require_unlocked(request)
        try:
            removed_name = settings_store.remove_professor(netid)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True, "removed": removed_name}

    @app.post("/api/settings/professors/{netid}/key")
    async def api_set_professor_key(request: Request, netid: str, body: ProfessorKeyBody):
        _require_unlocked(request)
        try:
            settings_store.set_professor_key(netid, body.key)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @app.post("/api/settings/professors/{netid}/backup-key")
    async def api_set_professor_backup_key(
        request: Request, netid: str, body: ProfessorBackupKeyBody
    ):
        _require_unlocked(request)
        try:
            settings_store.set_professor_backup_key(netid, body.backup_key)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @app.post("/api/settings/passphrase")
    async def api_set_passphrase(request: Request, body: PassphraseBody):
        _require_unlocked(request)
        if body.passphrase != body.confirm:
            raise HTTPException(400, "Passphrases did not match.")
        if not body.passphrase:
            raise HTTPException(400, "Passphrase cannot be empty.")
        hashed = auth.hash_passphrase(body.passphrase)
        settings_store.set_value("webui.passphrase_hash", hashed)
        return {"ok": True}

    @app.delete("/api/settings/passphrase")
    async def api_clear_passphrase(request: Request):
        _require_unlocked(request)
        settings_store.unset_value("webui.passphrase_hash")
        return {"ok": True}

    @app.post("/api/settings/values")
    async def api_set_setting_value(request: Request, body: SettingValueBody):
        _require_unlocked(request)
        if body.path not in _directly_editable_paths():
            raise HTTPException(400, f"'{body.path}' is not an editable setting.")
        value = body.value.strip()
        if not value:
            raise HTTPException(400, "Value cannot be blank — use the remove action instead.")
        settings_store.set_value(body.path, value)
        return {"ok": True}

    @app.post("/api/settings/values/generate")
    async def api_generate_setting_value(request: Request, body: GenerateValueBody):
        _require_unlocked(request)
        if body.path not in _directly_editable_paths():
            raise HTTPException(400, f"'{body.path}' is not an editable setting.")
        settings_store.set_value(body.path, secrets.token_urlsafe(32))
        return {"ok": True}

    @app.delete("/api/settings/values")
    async def api_unset_setting_value(request: Request, path: str):
        _require_unlocked(request)
        if path not in _directly_editable_paths():
            raise HTTPException(400, f"'{path}' is not an editable setting.")
        settings_store.unset_value(path)
        return {"ok": True}

    # What a conversation's folder keeps, as two yes/no choices. They live in
    # preferences.toml rather than settings.toml, because they are a person's
    # own preference about their own files and not part of how this
    # installation is set up — which also means a shared settings file can set
    # them for a group, and this still shows what is actually in effect.
    _FOLDER_CHOICES = {
        "keep_supplied_documents": False,
        "keep_job_outputs": True,
    }

    @app.get("/api/settings/conversation-folder")
    async def api_conversation_folder_settings(request: Request):
        """What a conversation's folder is currently set to keep."""
        _require_unlocked(request)
        return {key: is_on(key, default) for key, default in _FOLDER_CHOICES.items()}

    @app.post("/api/settings/conversation-folder")
    async def api_set_conversation_folder_settings(
        request: Request, body: FolderChoicesBody
    ):
        """Change what a conversation's folder keeps.

        Written into this person's own ``preferences.toml``, which is where
        their adjustments to any plugin's settings go, so that the choice is
        made in one place whether it is made here or by hand. It applies to work
        started from now on; what is already on disk is left where it is.
        """
        _require_unlocked(request)
        from src.paths import preferences_path
        from src.plugin_preferences import set_live

        path = preferences_path()
        for key in _FOLDER_CHOICES:
            value = getattr(body, key)
            if value is not None:
                set_live(path, "webui", key, "true" if value else "false")
        return {key: is_on(key, default) for key, default in _FOLDER_CHOICES.items()}

    def _preferences_payload() -> dict:
        """Everything the settings page's preferences list is drawn from."""
        from src.paths import PACKAGE_ROOT, preferences_path
        from src.preferences_editor import preference_inventory, preferences_problem

        configured = settings_store.get_shared_settings_path()
        shared = configured if configured is not None and configured.exists() else None
        path = preferences_path()
        return {
            "sections": preference_inventory(
                plugins_dir=PACKAGE_ROOT / "plugins",
                package_defaults=PACKAGE_ROOT / "settings.default.toml",
                shared=shared,
                preferences=path,
            ),
            "problem": preferences_problem(path),
            "has_shared_file": shared is not None,
        }

    @app.get("/api/settings/preferences")
    async def api_preferences(request: Request):
        """Every adjustable setting, what it is set to now, and which layer decided that."""
        _require_unlocked(request)
        return _preferences_payload()

    @app.post("/api/settings/preferences")
    async def api_set_preference(request: Request, body: PreferenceBody):
        """Save one setting in this person's own ``preferences.toml``.

        Refused, with the reason in plain words, if the value isn't one the
        sandbox could load — nothing is written in that case. Settings are read
        when the sandbox starts, so a change applies after the next restart.
        """
        _require_unlocked(request)
        from src.paths import PACKAGE_ROOT, preferences_path
        from src.preferences_editor import save_preference

        try:
            save_preference(
                preferences_path(), PACKAGE_ROOT / "plugins",
                PACKAGE_ROOT / "settings.default.toml",
                body.section, body.key, body.value,
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError as error:
            raise HTTPException(500, f"Could not save your preferences: {error}") from None
        return _preferences_payload()

    @app.delete("/api/settings/preferences")
    async def api_reset_preference(request: Request, section: str, key: str):
        """Remove this person's own value for a setting, so the default or the group's value applies."""
        _require_unlocked(request)
        from src.paths import PACKAGE_ROOT, preferences_path
        from src.preferences_editor import reset_preference

        try:
            reset_preference(
                preferences_path(), PACKAGE_ROOT / "plugins",
                PACKAGE_ROOT / "settings.default.toml", section, key,
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError as error:
            raise HTTPException(500, f"Could not save your preferences: {error}") from None
        return _preferences_payload()

    @app.get("/api/settings/shared-inventory")
    async def api_shared_settings_inventory(request: Request):
        """Every setting a group could share, and what their file already says.

        What the guided editor is built from: the same gathering the plain draft
        comes from, as data rather than a file, so it can be shown as a form
        instead of a hundred commented lines to read through.
        """
        _require_unlocked(request)
        from src.paths import PACKAGE_ROOT
        from src.shared_settings import inventory

        configured = settings_store.get_shared_settings_path()
        existing = configured if configured is not None and configured.exists() else None
        return {
            "sections": inventory(
                plugins_dir=PACKAGE_ROOT / "plugins",
                package_defaults=PACKAGE_ROOT / "settings.default.toml",
                existing=existing,
            ),
            "existing_path": str(existing) if existing is not None else None,
        }

    @app.post("/api/settings/shared-draft")
    async def api_build_shared_settings(request: Request, body: SharedDraftBody):
        """Build a shared settings file from what someone chose in the editor.

        Handed back to download, never saved: the sandbox does not write shared
        settings files, and has no idea where a group keeps theirs.
        """
        _require_unlocked(request)
        from src.paths import PACKAGE_ROOT
        from src.shared_settings import render_chosen

        try:
            text = render_chosen(
                plugins_dir=PACKAGE_ROOT / "plugins",
                package_defaults=PACKAGE_ROOT / "settings.default.toml",
                chosen=body.chosen,
            )
        except ValueError as error:
            # A value the person typed, so the message is for them.
            raise HTTPException(400, str(error)) from error
        return Response(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="shared-settings.toml"'},
        )

    @app.get("/api/settings/shared-draft")
    async def api_shared_settings_draft(request: Request):
        """Hand back a shared settings draft to download.

        The same file ``python main.py settings export-shared`` writes, for
        whoever looks after a group's settings but doesn't work at a terminal.
        Downloaded rather than saved anywhere: the sandbox never writes a shared
        settings file, and it has no idea where this group keeps theirs.

        Carries across whatever the shared file already decides, if one is
        configured, and marks anything that has appeared since — the same as
        ``--from`` on the command line, which is what makes coming back for a
        second draft worth doing.
        """
        _require_unlocked(request)
        from src.paths import PACKAGE_ROOT
        from src.shared_settings import build_shared_settings

        configured = settings_store.get_shared_settings_path()
        existing = configured if configured is not None and configured.exists() else None
        text = build_shared_settings(
            plugins_dir=PACKAGE_ROOT / "plugins",
            package_defaults=PACKAGE_ROOT / "settings.default.toml",
            existing=existing,
        )
        return Response(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="shared-settings.toml"'},
        )

    @app.post("/api/settings/sources")
    async def api_set_usage_source(request: Request, body: SourceBody):
        _require_unlocked(request)
        # Read before the change and again after, so the move is told where
        # the work was and where it now goes rather than guessing either.
        was = settings_store.get_shared_write_source(body.netid)
        try:
            settings_store.set_professor_usage_source(
                body.netid, body.path, mode=body.mode
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, **_move_their_work(body.netid, was)}

    @app.delete("/api/settings/sources")
    async def api_clear_usage_source(request: Request, netid: str):
        _require_unlocked(request)
        was = settings_store.get_shared_write_source(netid)
        if not settings_store.clear_professor_usage_source(netid):
            raise HTTPException(404, f"No usage folder is set for '{netid}'.")
        return {"ok": True, **_move_their_work(netid, was)}

    # ── Models ───────────────────────────────────────────────────────────────
    # Adding a model means two things the browser has to wait for: looking its
    # price up, and finding out what it can do by trying it. The second is why
    # this exists at all — a model whose capabilities are unknown is recorded
    # as unable to read images, and chat needs that, so it would be added and
    # then refused. See src/models/capabilities.py.

    @app.get("/api/settings/models")
    async def api_settings_models(request: Request):
        """List every model in the catalog with what is known about each."""
        _require_unlocked(request)
        # In a worker thread: it may ask an endpoint over the network, and
        # waiting on the event loop would stall every other request meanwhile.
        await run_in_threadpool(_bring_model_lists_up_to_date)
        return {"models": _models_with_capabilities()}

    # Sync, like /api/pick-path above and for the same reason: testing a model
    # is several requests to a provider end to end, and awaiting it on the
    # event loop would freeze every other request the browser makes — the
    # settings page would stop responding while it ran.
    @app.post("/api/settings/models")
    def api_add_model(request: Request, body: AddModelBody):
        """Add a model by name, then find out what it can do and record that."""
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        name = _provider_model_name(body)
        from src.config import get_api_key
        from src.models import add_model_to_catalog

        api_key, _ = get_api_key(professor)
        try:
            model_name, _entry = add_model_to_catalog(name, api_key=api_key)
        except Exception as e:
            # Almost always the price lookup: a misspelled name, or a provider
            # PortKey doesn't price. Either way the model was not added.
            raise HTTPException(400, str(e)) from e
        return {"model": model_name, "capabilities": _capability_summary(model_name)}

    @app.post("/api/settings/models/stream")
    def api_add_model_streaming(request: Request, body: AddModelBody):
        """Add a model the same way, but say what is happening while it runs.

        Testing a model is five provider requests one after another, which is
        long enough that a box saying nothing reads as a box that has stopped.
        This reports each step as it starts, so the wait can be shown as a bar
        that moves and a line that names what is being asked.

        Sends a stream of events rather than one answer at the end: a
        ``progress`` event per step, then either ``done`` with what was found
        or ``error`` with what went wrong.
        """
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        name = _provider_model_name(body)
        from src.config import get_api_key
        from src.models import add_model_to_catalog
        from src.models.capabilities import TESTING_STEPS

        api_key, _ = get_api_key(professor)

        # Already here: say so and spend nothing. Adding it again would repeat
        # every billed request to learn what the catalog already records.
        existing = _catalog_model_names()
        if name.split("/", 1)[1] in existing:
            already = name.split("/", 1)[1]
            def already_stream():
                yield _sse({"type": "done", "model": already, "already": True,
                            "capabilities": _capability_summary(already)})
            return _sse_response(already_stream())

        def event_stream():
            # A plain generator, for the reason given at the chat stream below:
            # everything here blocks, and Starlette runs a non-async generator
            # in a worker thread instead of on the event loop.
            #
            # The work itself runs in a thread of its own because the steps are
            # reported from inside it, partway through a call that does not
            # return until all of them are done. The queue is how the two meet:
            # the worker puts each step in as it starts, this loop takes them
            # out and sends them on.
            updates: "queue.Queue[Optional[str]]" = queue.Queue()
            outcome: dict = {}

            def work():
                try:
                    model_name, _entry = add_model_to_catalog(
                        name, api_key=api_key, on_progress=updates.put
                    )
                    outcome["model"] = model_name
                except Exception as error:
                    # Almost always the price lookup: a misspelled name, or a
                    # provider PortKey doesn't price.
                    outcome["error"] = str(error)
                finally:
                    updates.put(None)   # However it ended, stop the loop below.

            threading.Thread(target=work, daemon=True).start()

            step = 0
            while True:
                label = updates.get()
                if label is None:
                    break
                step += 1
                yield _sse({"type": "progress", "step": step,
                            "total": TESTING_STEPS, "label": label})

            if "error" in outcome:
                yield _sse({"type": "error", "message": outcome["error"]})
                return
            model_name = outcome["model"]
            yield _sse({"type": "done", "model": model_name, "already": False,
                        "capabilities": _capability_summary(model_name)})

        return _sse_response(event_stream())

    @app.post("/api/settings/models-test-all")
    def api_test_all_models(request: Request, body: TestModelBody):
        """Test every model in the catalog, several at a time, and say how each went.

        Models the provider says no longer exist are removed from the catalog,
        so this leaves it holding only models that can be used.

        Sends a stream of events: one ``result`` per model as it finishes
        (``status`` is ``tested``, ``removed``, ``unreachable`` or ``failed``,
        with ``done`` and ``total`` counts), then a final ``done``.
        """
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        from src.config import get_api_key
        from src.models import load_model_catalog, save_model_catalog
        from src.models.capabilities import (
            apply_capability_report, probe_models_concurrently,
        )

        api_key, _ = get_api_key(professor)

        def event_stream():
            # Only this generator touches the catalog file; the background
            # threads just ask the providers, so answers cannot overwrite each other.
            catalog = load_model_catalog()
            names = sorted(catalog.get("models", {}), key=str.lower)
            removed = 0
            for count, (name, report, error) in enumerate(
                probe_models_concurrently(names, api_key), start=1
            ):
                if error:
                    status, note = "failed", error
                elif report.missing:
                    catalog["models"].pop(name, None)
                    save_model_catalog(catalog)
                    removed += 1
                    status, note = "removed", "no longer exists"
                elif not report.reachable:
                    status = "unreachable"
                    note = report.unsettled[0] if report.unsettled else "could not be reached"
                else:
                    catalog["models"][name] = apply_capability_report(
                        catalog["models"][name], report
                    )
                    save_model_catalog(catalog)
                    status, note = "tested", ""
                yield _sse({"type": "result", "model": name, "status": status,
                            "note": note, "done": count, "total": len(names)})
            yield _sse({"type": "done", "total": len(names), "removed": removed})

        return _sse_response(event_stream())

    @app.post("/api/settings/models-update-pricing")
    def api_update_pricing(request: Request):
        """Fetch current prices for every catalog model from PortKey."""
        _require_unlocked(request)
        from src.models import update_all_pricing

        result = update_all_pricing()
        return {
            "changed": result["changed"],
            "unchanged": result["unchanged"],
            "failed": [{"model": n, "reason": r} for n, r in result["failed"]],
            "skipped": result["skipped"],
        }

    # ':path' because a model on an endpoint can have a slash in its own name
    # (my_cluster:meta-llama/Llama-3-70B), which a plain parameter will not match.
    @app.post("/api/settings/models/{model_name:path}/test")
    def api_test_model(request: Request, model_name: str, body: TestModelBody):
        """Try a model already in the catalog again and save what comes back.

        Refreshes capability information, including whether the model can
        read images.
        """
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        from src.config import get_api_key
        from src.models import load_model_catalog, save_model_catalog
        from src.models.capabilities import (
            apply_capability_report, probe_model_capabilities, testing_target,
        )

        catalog = load_model_catalog()
        if model_name not in catalog.get("models", {}):
            raise HTTPException(404, f"'{model_name}' isn't in the catalog.")

        api_key, _ = get_api_key(professor)
        try:
            client, asked_as = testing_target(model_name, api_key)
        except ValueError as e:
            # A model whose endpoint is no longer configured.
            raise HTTPException(400, str(e)) from e
        report = probe_model_capabilities(asked_as, client)
        if report.missing:
            # 410 rather than 502: there is nothing wrong with the request or
            # the connection, the model simply isn't there any more. The page
            # offers to take the entry out rather than doing it unasked — a
            # model can 404 for a day while a provider is mid-change.
            raise HTTPException(
                410,
                f"'{model_name}' no longer exists, so there was nothing to test. "
                "Every request for it will fail. You can remove it from the catalog.",
            )
        if not report.reachable:
            raise HTTPException(
                502,
                "That model could not be reached, so nothing was changed. "
                + (report.unsettled[0] if report.unsettled else ""),
            )
        catalog["models"][model_name] = apply_capability_report(
            catalog["models"][model_name], report
        )
        save_model_catalog(catalog)
        return {
            "model": model_name,
            "settled": report.settled,
            "unsettled": report.unsettled,
            "capabilities": _capability_summary(model_name),
        }

    @app.delete("/api/settings/models/{model_name:path}")
    async def api_remove_model(request: Request, model_name: str):
        """Take a model out of the catalog.

        For an entry a provider has retired: it cannot be used, and every
        request naming it fails. Removing is not automatic — see the note on
        the test route.
        """
        _require_unlocked(request)
        from src.models import remove_model_from_catalog

        if not remove_model_from_catalog(model_name):
            raise HTTPException(404, f"'{model_name}' isn't in the catalog.")
        return {"ok": True, "removed": model_name}

    def _listed_price(model: str) -> dict | None:
        """The catalog's input/output price for a model, or None if it has none.

        Looked up directly rather than through get_model_pricing(), which would
        quietly answer with a stand-in model's price for an unlisted one.
        """
        try:
            from src.models.catalog import get_pricing_unit, load_model_catalog

            entry = load_model_catalog()["models"].get(model) or {}
            if "input" not in entry or "output" not in entry:
                return None
            return {"input": entry["input"], "output": entry["output"],
                    "unit": get_pricing_unit(),
                    "updated": entry.get("last_sync")}
        except Exception:
            return None

    @app.get("/api/models")
    async def api_models(request: Request, professor: str):
        _require_unlocked(request)
        _validated_professor(professor)
        # The models on this installation's own endpoints, so one newly loaded
        # on a cluster is in the menu without anyone adding it. In a worker
        # thread for the same reason as the settings page's list.
        await run_in_threadpool(_bring_model_lists_up_to_date)
        names = models_in_reading_order()
        models = [
            {
                "name": m,
                "supports_vision": model_supports_vision(m),
                # Whether this model accepts temperature/top-p at all — some
                # reasoning models refuse them entirely (see
                # model_accepts_sampling_params's docstring). The front end
                # uses this to hide those two controls rather than let a
                # professor set them and have the request fail.
                "accepts_sampling_params": model_accepts_sampling_params(m),
                # The longest reply this model can be asked for. Some reasoning
                # models spend part of their allowance on thinking that never
                # appears in the answer, so they carry a larger one; shown
                # because a person choosing a model for a long piece of work
                # has no other way to find out.
                # With the setting at "max", that is the model's own limit
                # wherever testing found one.
                "max_response_tokens": response_cap(m, PROMPT_MAX_TOKENS),
                # The most it *can* write, where testing found out — what the
                # Max button beside a response-length box fills in. None where
                # the provider never said, and then there is no button.
                "max_output_tokens": get_model_max_output_tokens(m),
                # Who the model belongs to, for grouping the menu. Worked out
                # from the route it is reached by, except where that route
                # resells somebody else's — see model_owner().
                "owner": model_owner(m),
                # What it costs per million words-ish (tokens) in and out, shown
                # at the right of the picker. None for a model with no price on
                # file, such as one on an endpoint of the person's own.
                "price": _listed_price(m),
            }
            for m in names
        ]
        # Which model a new conversation starts on. Resolved from the catalog's
        # config.defaults rather than named here, so that a provider retiring a
        # model doesn't leave every professor picking a new default by hand:
        # the next choice in the list takes over, and failing that the cheapest
        # model that can read an image (a chat question may carry a document).
        try:
            default = resolve_model(role=CHAT_ROLE)
        except ValueError:
            # No vision-capable model in the catalog at all. Better to open on
            # something than to refuse to render the picker.
            default = names[0] if names else None
        return {"models": models, "default": default}

    @app.get("/api/usage")
    async def api_usage(request: Request, professor: str):
        _require_unlocked(request)
        _validated_professor(professor)
        tracker = TokenTracker(professor=professor)
        # The same answer the terminal report prints, from the same method,
        # rather than a second copy of the arithmetic here. The copy this
        # replaced read the budget from the global setting instead of from
        # this professor's tracker, and left out the two warning flags — so
        # the sidebar had no way to say someone was over budget.
        budget = tracker.get_monthly_budget_status()
        # A folder named in the settings and missing from the disk contributes
        # nothing, which on its own looks exactly like a person who has spent
        # nothing. The panel says which folder, rather than showing a total
        # that quietly excludes it.
        from src.tracking.token_tracker import BUDGET_WARNING_THRESHOLD, unreadable_folders

        missing = [str(s.resolved_path()) for s in unreadable_folders()
                   if (s.professor or "").strip().lower() == professor.strip().lower()]
        # Claude Code spend by this person counts against their budget too,
        # so the percentage and the warnings are worked out on the whole bill.
        development = _development_spend(professor)
        dev_month = development["month"] if development else 0.0
        spent = budget["monthly_usage"]["total_cost"] + dev_month
        limit = tracker.monthly_limit
        percentage = spent / limit * 100 if limit > 0 else 0.0
        return {
            "development": development,
            "unreadable_folders": missing,
            "month": budget["monthly_usage"],
            # Money put back by hand, and how many calls made it necessary.
            # Kept as their own figures rather than folded into the month, so
            # the page can show a corrected total and still say it was
            # corrected.
            "cost_adjustment": budget.get("cost_adjustment", 0.0),
            "unreported_calls": budget.get("unreported_calls", 0),
            "adjustments": tracker.list_cost_adjustments(),
            "all_time": tracker.get_all_time_usage(),
            "model_usage": tracker.usage_data.get("model_usage", {}),
            # Alternate services, each on its own, carrying tokens and no money.
            # Kept out of the figures above on purpose: those are what the
            # university is billed for and what the budget is measured against.
            # Usually empty — only someone using an endpoint of their own from
            # the command line has anything here.
            "endpoint_usage": tracker.usage_data.get("endpoint_usage", {}),
            "budget": {
                "monthly_limit": tracker.monthly_limit,
                "usage_percentage": percentage,
                "remaining_budget": max(0.0, limit - spent),
                "is_exceeded": spent >= limit,
                "approaching_limit": percentage > BUDGET_WARNING_THRESHOLD,
            },
        }

    @app.post("/api/conversations/{conversation_id}/reveal")
    async def api_reveal_conversation_folder(
        conversation_id: str, request: Request, professor: str
    ):
        """Open one conversation's folder in this computer's file browser.

        Everything belonging to the conversation is in there — the
        conversation itself, a readable note of the settings that produced it,
        the documents supplied to it, and any files a job produced — so that a
        whole piece of work can be looked at, kept or cited as one thing.
        """
        _require_unlocked(request)
        _validated_professor(professor)
        _require_same_computer(request)
        store, _conv = _load_conversation(professor, conversation_id)
        folder = store.folder(conversation_id)
        if not file_picker.reveal(folder):
            raise HTTPException(
                500,
                "This computer could not open a file browser. The folder is at "
                f"{folder}",
            )
        return {"opened": True, "path": str(folder)}

    @app.post("/api/usage/adjust")
    async def api_adjust_usage(request: Request, body: AdjustUsageBody):
        """Correct a month's total to match what was actually billed.

        Takes the real figure — the one on the bill, which at Princeton means
        asking OIT — and records the difference between it and what the
        sandbox measured. The measurements are left as they are; the
        correction stands beside them.
        """
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        tracker = TokenTracker(professor=professor)
        try:
            entry = tracker.record_cost_adjustment(
                body.stated_total, month=body.month or None, note=body.note or "",
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        return {"adjustment": entry, "total": tracker.get_monthly_budget_status()}

    @app.get("/api/conversations")
    async def api_list_conversations(request: Request, professor: str):
        _require_unlocked(request)
        _validated_professor(professor)
        store = conversation.ConversationStore(professor)
        conversations = store.list_conversations()
        for c in conversations:
            c["models"] = sorted({_as_the_catalog_knows_it(name) for name in c["models"]})
        # Where each model ran and who made it, so the filter can offer them
        # by service and then by company rather than as one long alphabetical
        # run. Worked out here because the catalog and the endpoints are here,
        # and because the name a reply came back under is often not in the
        # catalog at all. In a worker thread because the list of who makes
        # which model may be out of date and asked for again.
        await run_in_threadpool(refresh_model_makers)
        groups = {
            name: {
                # None for the sandbox itself: the browser names it.
                "service": model_endpoint(name),
                "company": model_company(name),
            }
            for c in conversations for name in c["models"]
        }
        return {"conversations": conversations, "model_groups": groups}

    @app.post("/api/conversations")
    async def api_create_conversation(request: Request, body: NewConversationBody):
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        store = conversation.ConversationStore(professor)
        model = _as_the_catalog_knows_it(body.model) if body.model \
            else resolve_model(role=CHAT_ROLE)
        conv = store.create(model=model)
        return conv.to_dict()

    @app.get("/api/conversations/{conversation_id}")
    async def api_get_conversation(request: Request, conversation_id: str, professor: str):
        _require_unlocked(request)
        professor = _validated_professor(professor)
        _store, conv = _load_conversation(professor, conversation_id)
        return conv.to_dict()

    @app.delete("/api/conversations/{conversation_id}")
    async def api_delete_conversation(request: Request, conversation_id: str, professor: str):
        _require_unlocked(request)
        professor = _validated_professor(professor)
        store = conversation.ConversationStore(professor)
        if not store.delete(conversation_id):
            raise HTTPException(404, "Conversation not found.")
        return {"deleted": True}

    @app.patch("/api/conversations/{conversation_id}")
    async def api_rename_conversation(request: Request, conversation_id: str, body: RenameConversationBody):
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        store, conv = _load_conversation(professor, conversation_id)
        title = body.title.strip()
        if not title:
            raise HTTPException(400, "Title cannot be blank.")
        conv.title = title[:80]
        store.save(conv)
        return conv.to_dict()

    @app.get("/api/conversations/{conversation_id}/export")
    async def api_export_conversation(
        request: Request, conversation_id: str, professor: str, format: str = "docx"
    ):
        """Download a conversation as a transcript (Word, PDF, Markdown or plain text)."""
        _require_unlocked(request)
        professor = _validated_professor(professor)
        _store, conv = _load_conversation(professor, conversation_id)
        if format not in export.FORMATS:
            supported = ", ".join(sorted(export.FORMATS))
            raise HTTPException(400, f"Unsupported export format '{format}'. Supported: {supported}.")

        content_type, ext = export.FORMATS[format]
        safe_title = "".join(c if c.isalnum() or c in " -_" else "_" for c in conv.title).strip()
        safe_title = safe_title or "conversation"
        tmp_dir = tempfile.mkdtemp(prefix="pu_webui_export_")
        output_path = os.path.join(tmp_dir, f"{safe_title}.{ext}")
        try:
            export.export_conversation(conv, format, output_path)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        # The temp directory is only safe to remove once the file has
        # actually finished streaming to the browser — FileResponse's
        # background task runs after the response body is fully sent, not
        # before, unlike a plain try/finally around the return.
        return FileResponse(
            output_path,
            media_type=content_type,
            filename=f"{safe_title}.{ext}",
            background=BackgroundTask(shutil.rmtree, tmp_dir, ignore_errors=True),
        )

    @app.post("/api/attachments")
    async def api_upload_attachment(
        request: Request, professor: str = Form(...), file: UploadFile = File(...),
        conversation_id: str = Form(""),
    ):
        """Prepare an uploaded document or picture so it can be attached to a chat turn.

        A document: the AI gateway this project uses has no native
        file-upload support (see attachments.py's module docstring), so the
        browser uploads the file here first; the extracted text this returns
        is what the front end then sends along with the next /api/chat call,
        not the original file.

        A picture: checked, converted or made smaller if it needs to be, and
        kept in the conversation's folder whatever ``keep_supplied_documents``
        says, because it is sent to the model again on every later turn. What
        this returns names the kept file; the next /api/chat call sends that
        name back, not the picture.
        """
        _require_unlocked(request)
        _validated_professor(professor)
        if not file.filename:
            raise HTTPException(400, "No filename was provided with the upload.")

        data = await file.read()
        if attachments.is_image(file.filename):
            return await _attach_picture(professor, conversation_id, file.filename, data)

        fd, tmp_path = tempfile.mkstemp(prefix="pu_webui_upload_")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            doc = attachments.extract_text(tmp_path, file.filename)
            # Whatever installed plugins say they could do with this file, while
            # it is still on disk for them to look inside. This route does not
            # know what any of them is; see UiAttachmentOffer.
            offers = jobs.attachment_offers(_get_plugins(), file.filename, tmp_path)
        except attachments.AttachmentError as e:
            raise HTTPException(400, str(e)) from e
        finally:
            os.unlink(tmp_path)

        kept = _keep_supplied_document(professor, conversation_id, file.filename, data)
        return {
            "filename": doc.filename, "text": doc.text, "char_count": doc.char_count,
            # Jobs the browser may offer for this file beside sending it; usually none.
            "offers": offers,
            # Where the document itself was put, if it was kept at all. The
            # browser shows nothing for this; it is here so that what happened
            # to somebody's file is answerable rather than invisible.
            "saved_as": kept,
        }

    async def _attach_picture(professor: str, conversation_id: str, filename: str, data: bytes):
        """The picture half of POST /api/attachments — see that route's docstring."""
        if not conversation_id:
            raise HTTPException(400, "Open or start a conversation before attaching a picture.")
        try:
            picture = await run_in_threadpool(attachments.prepare_image, data, filename)
        except attachments.AttachmentError as e:
            raise HTTPException(400, str(e)) from e
        stem = os.path.splitext(os.path.basename(filename))[0] or "picture"
        kept = _file_into_conversation(professor, conversation_id, stem + picture.extension, picture.data)
        if kept is None:
            raise HTTPException(
                400, f"'{filename}' could not be kept with this conversation, so it can't be "
                     "attached. Check that the conversation still exists and its folder can be written to.",
            )
        return {
            "kind": "image", "filename": filename, "stored_as": kept,
            "width": picture.width, "height": picture.height,
        }

    @app.get("/api/conversations/{conversation_id}/attachments/{stored_as}")
    async def api_attached_picture(
        request: Request, conversation_id: str, stored_as: str, professor: str
    ):
        """Return a picture attached to one of this conversation's messages, to show in the transcript.

        Only a file a message in this conversation names as its attached
        picture is served, so this can't be used to fetch anything else from
        the folder.
        """
        _require_unlocked(request)
        professor = _validated_professor(professor)
        store, conv = _load_conversation(professor, conversation_id)
        named = any(
            a.kind == "image" and a.stored_as == stored_as
            for m in conv.messages for a in m.attachments
        )
        path = store.attachments_dir(conv.id) / os.path.basename(stored_as)
        if not named or not path.is_file():
            raise HTTPException(404, "Picture not found.")
        return FileResponse(str(path))

    # ── Plugin composer actions ──────────────────────────────────────────────
    # Background jobs (translate/transcribe/...) triggered from a
    # conversation's composer, distinct from the ordinary chat turn above —
    # see jobs.py's module docstring for the full design.

    @app.get("/api/plugin-actions")
    async def api_plugin_actions(request: Request):
        """List every installed plugin's declared composer action."""
        _require_unlocked(request)
        actions = jobs.list_ui_actions(_get_plugins())
        return {"actions": [asdict(a) for a in actions]}

    @app.post("/api/plugins/install")
    def api_install_plugin(request: Request, body: InstallPluginBody):
        """Fetch a plugin from a git repository, then restart into it.

        Restarted rather than reloaded, and that is not caution — it is the
        only thing that works. A plugin contributes orchestration methods to
        SandboxProcessor, and those are gathered by its class statement the
        first time it is imported (see _discover_plugin_mixins). By the time
        anybody is looking at a chat window that has happened. Re-scanning the
        plugins folder in this process would put the new plugin in the menu
        and leave the methods behind it missing, which is worse than not
        showing it at all. Setup takes the same route for the same shape of
        reason — see _serve_setup's docstring.
        """
        _require_unlocked(request)

        # From this computer only, whatever the passphrase says. Everything
        # else the web interface can do is bounded by what the sandbox does:
        # spend a budget, read a conversation, change a setting. This one puts
        # new program code on the machine and runs it as part of the sandbox,
        # with the API keys, and that is not something to be reachable across
        # a network because somebody knew a passphrase. The command line is
        # still there for anybody genuinely administering this remotely.
        _require_installing_from_this_computer(request)

        # An install only ever ends in a restart, so the same rule as an
        # update: nothing running, and nothing allowed to start meanwhile.
        _close_for_a_restart()

        from src.paths import PACKAGE_ROOT

        install = sys.modules["_pu_webui_plugin_install"]
        # Install into the same folder the plugin loader scans.
        try:
            with _reopen_if_this_fails():
                installed = install.install_from_git(
                    body.repository, body.folder, PACKAGE_ROOT / "plugins")
        except install.InstallError as e:
            # Keep a record of failed installs even if the browser cannot
            # display the response.
            logging.warning("Could not install a plugin from %r into %r: %s",
                            body.repository, body.folder, e)
            raise HTTPException(400, str(e)) from e

        # The browser then waits for the sandbox to answer again, the same way
        # the last page of setup does.
        _restart_soon(_RESTART_AFTER_AN_INSTALL_SECONDS)
        return {
            "installed": installed.name,
            "commands": installed.commands,
            "restarting": True,
        }

    # ── Keeping the sandbox up to date ──────────────────────────────────
    # The same family as installing a plugin above, and guarded the same way:
    # these change the program code on this computer. See upgrade.py for what
    # an update actually does and what it refuses to do.

    # Not `async`: asking git where this copy is now runs a program, and an
    # ordinary function gets a thread of its own rather than holding up every
    # other request while it does.
    @app.get("/api/updates")
    def api_updates(request: Request):
        """Say what the last look for a newer version found."""
        _require_unlocked(request)
        _require_updating_from_this_computer(request)
        found = _what_was_last_found()
        if _it_was_about_somewhere_else(found):
            # Forgotten rather than shown, and looked for again for whoever
            # asks next.
            _remember_what_was_found(None)
            _look_for_an_update_in_the_background()
            found = None
        # checked_at of None is the page's signal that looking is still going
        # on, which is different from having looked and found nothing.
        return asdict(found) if found is not None else {"checked_at": None}

    # Deliberately not `async`, and deliberately a POST: this reaches the
    # network and writes git's own note of what has been published, so it is
    # neither quick nor free of effect. Written as an ordinary function,
    # FastAPI gives it its own thread instead of holding up every other
    # request — the same reasoning as api_pick_path above.
    @app.post("/api/updates/check")
    def api_check_for_updates(request: Request):
        """Look again, now, for a newer version of the sandbox."""
        _require_unlocked(request)
        _require_updating_from_this_computer(request)
        found = upgrade.check_for_updates()
        _remember_what_was_found(found)
        return asdict(found)

    @app.post("/api/updates/apply")
    def api_apply_update(request: Request):
        """Move this copy onto the newer version, saying what is happening.

        Streamed rather than answered at the end, because this takes long
        enough that a page with nothing on it looks broken — the same shape as
        adding a model above, and the same reasons for every part of it.
        """
        _require_unlocked(request)
        _require_updating_from_this_computer(request)

        # Asked before anything is streamed so the answer can be a plain
        # refusal. It is not what makes two updates impossible — apply_update
        # takes the lock itself, which closes the gap between asking and
        # starting — it is what makes the refusal readable.
        #
        # Closed for the whole update, not only checked: an update can take a
        # quarter of an hour, and a job started during it would be thrown
        # away by the restart at the end.
        _close_for_a_restart()

        told: "queue.Queue[Optional[tuple]]" = queue.Queue()
        outcome: dict = {}
        browser_has_been_told = threading.Event()

        def work():
            try:
                with _reopen_if_this_fails():
                    outcome["applied"] = upgrade.apply_update(
                        lambda step, label: told.put((step, label)))
            except upgrade.StoppedPartway as e:
                outcome["error"] = str(e)
                outcome["was"] = e.was
            except Exception as e:
                outcome["error"] = str(e)
            finally:
                told.put(None)
            if "applied" not in outcome:
                return
            # After the last event has gone, not before: the browser has to be
            # told where to look while there is still something listening to
            # tell it. But not only then. Restarting is decided here, not by
            # the stream, so that a browser closed partway still gets the
            # update it asked for — rather than new code on disk, and a sandbox
            # turning every job away until somebody restarts it by hand.
            browser_has_been_told.wait(_WAIT_FOR_THE_BROWSER_SECONDS)
            _restart_soon(_RESTART_AFTER_AN_UPDATE_SECONDS)

        # Started here, not by the stream: a stream only runs while a browser
        # is reading it.
        threading.Thread(target=work, daemon=True).start()

        def event_stream():
            while True:
                item = told.get()
                if item is None:
                    break
                step, label = item
                yield _sse({"type": "progress", "step": step,
                            "total": upgrade.TOTAL_STEPS, "label": label})

            if "error" in outcome:
                # "was" is only set when the new files are on disk and the
                # software they need is not: the one failure that leaves
                # anything behind, and so the only one with a choice to offer.
                stopped_partway = "was" in outcome
                yield _sse({
                    "type": "error",
                    "message": outcome["error"],
                    "can_retry": stopped_partway,
                    "can_undo": stopped_partway,
                    "was": outcome.get("was"),
                })
                return

            applied = outcome["applied"]
            yield _sse({
                "type": "done",
                "was": applied.was,
                "now": applied.now,
                "installed_dependencies": applied.installed_dependencies,
                "restarting": True,
            })
            # Reached once the event above has been handed over, which is when
            # the server asks for whatever comes next.
            browser_has_been_told.set()

        return _sse_response(event_stream())

    @app.post("/api/updates/undo")
    def api_undo_update(request: Request, body: UndoUpdateBody):
        """Put the files back to the version they were at before an update."""
        _require_unlocked(request)
        _require_updating_from_this_computer(request)
        try:
            back_at = upgrade.put_the_files_back(body.was)
        except upgrade.UpgradeError as e:
            logging.warning("Could not put the files back to %r: %s", body.was, e)
            raise HTTPException(400, str(e)) from e
        _remember_what_was_found(upgrade.check_for_updates())
        return {"back_at": back_at}

    @app.get("/api/languages")
    async def api_languages(request: Request):
        """List every registered language, for populating a 'language'-kind UiField as a dropdown.

        Plugins call ``register_language()`` at import time (see
        ``docs/plugin-authoring-guide.md``), so loading the plugin registry
        at least once (``_get_plugins()``, cached after the first call) is
        what guarantees ``LANGUAGE_MAP`` is fully populated before this
        reads it.
        """
        _require_unlocked(request)
        _get_plugins()
        from src.config import LANGUAGE_MAP
        languages = [{"code": code, "name": name} for code, name in LANGUAGE_MAP.items()]
        languages.sort(key=lambda lang: lang["name"])
        return {"languages": languages}

    @app.get("/api/plugin-actions/{action_id}/extension-fields")
    async def api_plugin_action_extension_fields(request: Request, action_id: str):
        """List any extra composer fields a language-extension plugin contributes for the languages chosen.

        Each language field in the form is passed by its own name, e.g.
        ``?source_language=jp&target_language=en``, since an extension may
        follow either side (see ``register_extension_ui_hooks``'s ``field``).
        The answer is one section per language field that has any, in the
        order given — ``{"sections": [{"language_field": "source_language",
        "fields": [...]}]}`` — so the form can show a translation's source
        options and destination options apart. A field name already used in
        an earlier section is left out of a later one: the form holds one
        value per name.

        See ``ExtensionUiHooks``'s docstring (``src/runtime/ui_action.py``):
        a language-extension plugin (e.g. an East-Asian translation or transcription extension)
        never gets its own composer entry, but can still register extra
        fields that appear as a subsection once its language is picked —
        this is the endpoint the composer polls (on every relevant-language
        change) to know what to render. ``action_id`` matters: the registry
        is keyed by action as well as language, because two different
        actions can register the
        same language token for entirely unrelated fields (translate's
        Kanbun checkbox and transcribe's vertical/spread/passes fields both
        apply to ``'jp'``, for instance); passing the wrong action_id here
        would silently return the other action's fields instead. Always
        returns an empty list (never an error) when no extension is
        installed for the given action/language pair, which is the normal
        case for most installations.
        """
        _require_unlocked(request)
        from src.runtime.ui_action import get_extension_ui_fields
        sections = []
        seen: set[str] = set()
        for language_field, token in request.query_params.multi_items():
            fields = [f for f in get_extension_ui_fields(action_id, token, field=language_field)
                      if f.name not in seen]
            seen.update(f.name for f in fields)
            if fields:
                sections.append({"language_field": language_field,
                                 "fields": [asdict(f) for f in fields]})
        return {"sections": sections}

    @app.post("/api/plugin-actions/{action_id}/preview")
    async def api_plugin_action_preview(request: Request, action_id: str):
        """Build the live system/user prompt preview for one composer action's form.

        Called by the two-pane preview panel after every change to the
        form — see ``UiPromptPreview``'s docstring
        (``src/runtime/ui_action.py``) for the full design. Returns
        ``{"available": False}`` rather than an error if the action's
        plugin doesn't implement ``preview_ui_action`` at all, so the panel
        can show "no live preview for this action" instead of a broken
        request.
        """
        _require_unlocked(request)
        body = await request.json()
        professor = _validated_professor(body.get("professor"))
        model = body.get("model") or None
        fields = body.get("fields") or {}
        if not isinstance(fields, dict):
            raise HTTPException(400, "fields must be a JSON object.")

        plugin = jobs.find_plugin_for_action(_get_plugins(), action_id)
        if plugin is None:
            raise HTTPException(404, f"No installed plugin offers the '{action_id}' action.")
        if not hasattr(plugin, "preview_ui_action"):
            return {"available": False}

        try:
            preview = plugin.preview_ui_action(fields, professor, model)
        except Exception as e:
            return {"available": False, "error": str(e)}
        return {"available": True, **asdict(preview)}

    @app.post("/api/jobs")
    async def api_start_job(
        request: Request,
        professor: str = Form(...),
        conversation_id: str = Form(...),
        action_id: str = Form(...),
        model: str | None = Form(None),
        fields_json: str = Form("{}"),
        files: list[UploadFile] = File(default_factory=list),
    ):
        """Start a plugin background job (translate/transcribe/...) in one conversation.

        The submitted form's non-file values arrive JSON-encoded in
        ``fields_json`` — which fields exist is entirely plugin-defined
        (see ``UiAction``/``UiField``), not a fixed set this route could
        declare individual ``Form(...)`` parameters for. Any uploaded files
        arrive as ordinary multipart file parts under the shared ``files``
        key.

        A browser sends the *contents* of a chosen file and never its
        location on disk, so those bytes have to be written down before a
        plugin can open them. They go to scratch space that the job deletes
        as soon as it finishes (see ``jobs.discard_scratch_dir()``), and
        never into the person's own data: the file already exists wherever
        they chose to keep it, and a second copy filed inside their usage
        history would grow with every job, forever, for no purpose either of
        them would recognise.

        One uploaded file puts its path in ``fields['file_path']``. Several
        — a professor picking a set of images, or a whole folder on a
        browser that supports it — arrive together in one directory, and
        ``fields['file_path']`` points at that directory instead: exactly
        the shape a plugin's ``run_ui_action`` already expects from a CLI
        user pointing ``-i`` at a folder (e.g.
        ``TranscriptionPlugin.run_ui_action``'s ``os.path.isdir(file_path)``
        branch). Either way, a plugin should read what it needs while it
        runs and not expect the files to still be there afterwards.
        """
        _require_unlocked(request)
        professor = _validated_professor(professor)
        try:
            fields = json.loads(fields_json)
        except json.JSONDecodeError as e:
            raise HTTPException(400, f"Invalid fields_json: {e}") from e
        if not isinstance(fields, dict):
            raise HTTPException(400, "fields_json must decode to a JSON object.")

        job_id = jobs.new_job_id()
        # A multipart part with no filename isn't a file — an empty file input
        # posts one — so those are dropped here. Each surviving part is paired
        # with its name so that the filter stays visible further down, where
        # the name is used to build a path. Reading it back off the part there
        # would give something that might be missing, which is not what this
        # list contains.
        uploaded: list[tuple[UploadFile, str]] = [(f, f.filename) for f in files if f.filename]
        if uploaded:
            # A browser sends the *contents* of a chosen file, never its
            # location on disk — that boundary is deliberate and not
            # something a web page can ask past. So the bytes have to be
            # written somewhere for the plugin to open.
            #
            # Somewhere, but not here: they go to a scratch folder the
            # operating system already cleans up after, and the job deletes
            # it as soon as it finishes. Keeping every one by default would
            # mean each translated document quietly stored twice — once where
            # the professor put it, once inside their usage data, growing
            # forever, for no purpose either of them would recognise.
            #
            # Unless someone asks for it. Turning on keep_supplied_documents
            # puts a copy in the conversation's own folder as well, so that the
            # documents a piece of work started from sit with the conversation
            # and the results, and the whole of it can be kept or cited. Off
            # unless chosen, so nobody pays that cost without meaning to.
            upload_dir = Path(tempfile.mkdtemp(prefix="pu_webui_job_"))
            for part, filename in uploaded:
                data = await part.read()
                with open(upload_dir / os.path.basename(filename), "wb") as out:
                    out.write(data)
                _keep_supplied_document(professor, conversation_id, filename, data)
            fields["_scratch_dir"] = str(upload_dir)
            if len(uploaded) == 1:
                only_name = os.path.basename(uploaded[0][1])
                fields["file_path"] = str(upload_dir / only_name)
                fields["file_name"] = uploaded[0][1]
            else:
                fields["file_path"] = str(upload_dir)
                fields["file_name"] = f"{len(uploaded)} images"

        store = conversation.ConversationStore(professor)
        try:
            job = jobs.start_job(
                plugins=_get_plugins(), action_id=action_id, fields=fields,
                professor=professor, model=model, conversation_id=conversation_id,
                conversation_store=store, job_store=_job_store, job_id=job_id,
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

        return {"job_id": job.id, "status": job.status}

    @app.get("/api/conversations/{conversation_id}/job-outputs/{job_id}")
    async def api_download_job_output(
        request: Request, conversation_id: str, job_id: str, professor: str
    ):
        """Download a finished job's one output file.

        Looks the file up server-side from the conversation's own
        ``job_result`` message rather than trusting a path from the
        browser — see ``Message.output_path``'s docstring in
        conversation.py.
        """
        _require_unlocked(request)
        professor = _validated_professor(professor)
        _store, conv = _load_conversation(professor, conversation_id)
        match = next(
            (m for m in conv.messages if m.kind == "job_result" and m.job_id == job_id), None
        )
        if match is None:
            raise HTTPException(404, "Job output not found.")
        # Rebuilt from the netID, job id and filename rather than read back
        # from the path recorded when the job ran — see resolve_output_path().
        # That path stops being true whenever the data folder moves, and
        # rebuilding also means the result can only ever land inside this
        # person's own job-output directory.
        path = jobs.resolve_output_path(
            professor, job_id, match.output_filename, match.output_path,
            conversation_id=conv.id,
        )
        if path is None or not path.exists():
            raise HTTPException(404, "Job output not found.")
        return FileResponse(str(path), filename=match.output_filename)

    @app.post("/api/chat")
    async def api_chat(request: Request, body: ChatBody):
        """Stream one chat turn back to the browser as Server-Sent Events.

        Emits a ``{"type": "delta", "text": ...}`` event per piece of new
        text as the model generates it, then exactly one final event: either
        ``{"type": "done", "conversation": {...}}`` with the fully updated
        conversation, or ``{"type": "error", "message": ...}`` if the model
        call failed. A plain ``fetch()`` + stream reader on the front end
        parses these — not the browser's native ``EventSource``, since that
        only supports GET requests and this needs a POST body.
        """
        _require_unlocked(request)
        professor = _validated_professor(body.professor)
        store, conv = _load_conversation(professor, body.conversation_id)
        if conv.active_job_id:
            raise HTTPException(
                409,
                "A background job is running in this conversation — start a new "
                "conversation if you'd like to keep chatting while it finishes.",
            )
        if body.model:
            conv.model = _as_the_catalog_knows_it(body.model)
        # Unlike `model` above, these three are applied unconditionally,
        # not gated on truthiness — the options popover always sends the
        # sampling values it currently shows (any of which may legitimately
        # be None, meaning "nothing chosen here, use the sandbox's own"), so this
        # is how a professor clears a previously-set override rather than
        # only ever being able to add one.
        conv.temperature = body.temperature
        conv.top_p = body.top_p
        conv.max_tokens = _conversation_max_tokens(body.max_tokens)
        # Unlike the three above, this is changed only when the request
        # actually mentions it. Those are numbers the options panel always
        # sends, so treating "absent" as "clear it" costs nothing; standing
        # instructions are a paragraph somebody wrote, and a request that
        # simply didn't mention them — an older tab, a script, a page that
        # hasn't finished loading — would otherwise wipe them silently and
        # the conversation would quietly stop following them mid-way.
        # Sending it explicitly as blank or null still clears it, which is
        # what emptying the box does.
        if "system_prompt" in body.model_fields_set:
            conv.system_prompt = (body.system_prompt or "").strip() or None

        # An attached document's text rides along in api_content (what the
        # model actually reads) rather than content (what the transcript
        # shows) — see Message's docstring in conversation.py. The typed
        # message can be blank (attach a document and just hit send).
        msg_attachments: list = []
        api_content: str | None = None
        if body.attachment and body.attachment.kind == "image":
            # The picture itself rides along later, read from the
            # conversation's folder each turn (see Conversation.api_messages());
            # here it is only checked and recorded. Checked before anything is
            # saved, so a refusal leaves the conversation as it was.
            picture = body.attachment
            stored_as = os.path.basename(picture.stored_as or "")
            if not stored_as or not (store.attachments_dir(conv.id) / stored_as).is_file():
                raise HTTPException(
                    400, f"The picture '{picture.filename}' is no longer with this conversation. "
                         "Attach it again.",
                )
            if not model_supports_vision(conv.model):
                raise HTTPException(
                    400, f"{conv.model} can't read images. Choose a model that can (the "
                         "model options say which), or remove the picture and send your message as text.",
                )
            msg_attachments = [conversation.Attachment(
                filename=picture.filename, kind="image", stored_as=stored_as,
            )]
            intro = f"[The professor attached a picture named '{picture.filename}'.]"
            api_content = f"{intro}\n\n{body.message}" if body.message.strip() else intro
        elif body.attachment:
            msg_attachments = [
                conversation.Attachment(
                    filename=body.attachment.filename, char_count=body.attachment.char_count
                )
            ]
            doc_block = (
                f"[The professor attached a document named '{body.attachment.filename}'. "
                "Its extracted text follows, then their message below it.]\n\n"
                f"--- {body.attachment.filename} ---\n{body.attachment.text}\n"
                f"--- end of {body.attachment.filename} ---"
            )
            api_content = f"{doc_block}\n\n{body.message}" if body.message.strip() else doc_block

        conv.messages.append(
            conversation.Message(
                role="user",
                content=body.message,
                timestamp=datetime.now().isoformat(),
                attachments=msg_attachments,
                api_content=api_content,
            )
        )
        # Save before the model replies so a page refresh or failed call
        # does not lose the message that was sent.
        store.save(conv)
        # Falls back to the attached filename when the professor attached a
        # document without typing anything alongside it, so a title-
        # generation failure still produces something more useful than an
        # empty string (see the "New conversation" fallback below).
        title_source = body.message.strip() or (body.attachment.filename if body.attachment else "")

        def event_stream():
            # A plain (non-async) generator, deliberately — everything in
            # this body is a blocking synchronous call (SandboxProcessor's
            # network requests to the AI gateway), and there's no real
            # awaiting to be done. Starlette's StreamingResponse detects
            # that this isn't an async generator and runs it in a background
            # thread via iterate_in_threadpool() instead of driving it
            # directly on the event loop. That distinction actually matters
            # here: an async generator with a blocking body never yields
            # control back to the loop between chunks, so the transport's
            # writes just pile up and all flush at once when the generator
            # finally finishes — which is exactly the "whole reply arrives
            # in one burst instead of streaming" bug this was.
            #
            # SandboxProcessor is imported here, not at module level, for an
            # unrelated reason: its class statement discovers every
            # installed plugin's registered mixins from sys.modules the
            # first time this module is imported — safe only once
            # load_plugins() has finished registering every plugin, which is
            # guaranteed by the time a request is being handled, but NOT
            # while this file itself is first executed during plugin loading
            # (see the module docstring above and plugins/prompt/plugin.py
            # for the same pattern).
            from src.runtime.sandbox_processor import SandboxProcessor

            final: dict | None = None
            try:
                sandbox = SandboxProcessor(
                    professor, model=conv.model,
                    temperature=conv.temperature, top_p=conv.top_p, max_tokens=conv.max_tokens_setting(),
                )
                # Passed on every turn, not just the first. The model is given
                # the conversation afresh each time and remembers nothing of its
                # own, so instructions sent once would stop applying the moment
                # a second message was sent.
                for event in sandbox.chat_service.stream_message(
                    conv.api_messages(image_url=_pictures_for(store, conv)),
                    system_prompt=conv.system_prompt,
                ):
                    if event["type"] == "delta":
                        yield _sse(event)
                    else:
                        final = event
            except Exception as e:
                yield _sse({"type": "error", "message": _chat_error_message(e)})
                return

            if final is None:
                # stream_message() always yields exactly one "done" event
                # once it stops iterating without raising — this only fires
                # if that contract is ever broken.
                yield _sse({"type": "error",
                            "message": "Chat request failed: no reply received."})
                return

            conv.messages.append(conversation.Message(
                role="assistant",
                content=final["content"],
                timestamp=datetime.now().isoformat(),
                model=conversation.reply_model_name(conv.model, final["model"]),
                prompt_tokens=final["prompt_tokens"],
                completion_tokens=final["completion_tokens"],
                cost=final["cost"],
                incomplete=final.get("incomplete", False),
            ))
            if conv.title == "New conversation" and len(conv.messages) >= 2:
                # Ask the model for a real title first (see
                # ChatService.generate_title()'s docstring for why this is
                # deliberately a separate, cheap call rather than the
                # conversation's own possibly-expensive model) — only fall
                # back to the literal opening words if that call itself
                # failed for any reason. Uses display_messages() rather than
                # api_messages() so an attached document's full extracted
                # text isn't resent (and billed) just to name the chat —
                # a filename hint is enough context for a title.
                generated_title = sandbox.chat_service.generate_title(conv.display_messages())
                conv.title = generated_title or title_source.strip()[:60] or conv.title
            store.save(conv)

            yield _sse({"type": "done", "conversation": conv.to_dict()})

        return _sse_response(event_stream())

    # Startup sweep: a fresh process
    # always starts with an empty _job_store, so any conversation whose
    # active_job_id is still set from before this process started is
    # unambiguously orphaned — clear it now rather than leaving that
    # conversation's composer locked forever with nothing actually running.
    jobs.sweep_stale_jobs(
        list(load_professor_config().keys()),
        lambda professor: conversation.ConversationStore(professor),
    )

    # Last, and on its own thread, so nothing above waits on the network.
    _look_for_an_update_in_the_background()

    return app


def log_file_path() -> Path:
    """Return the file the web interface writes its own log to."""
    from src.paths import data_root
    return data_root() / "webui.log"


def start_logging_to_a_file() -> Optional[Path]:
    """Start keeping the server's log where it can be read afterwards.

    When something goes wrong answering a question, the browser shows a short
    reference code and tells the professor to quote it to whoever looks after
    the installation, so that person can find the traceback. That promise was
    not kept: the log went to the terminal the sandbox was started from and
    nowhere else, so closing that window — or starting the sandbox from an icon,
    which is how most people start it — lost the only copy. The code was
    quotable and nothing could be looked up.

    So the same lines also go to a file in the data folder, alongside the usage
    records. It is capped and rolled over rather than left to grow, because
    nobody is going to notice a log file filling a disk.

    Nothing is raised if the file can't be opened — a sandbox that will not
    start because it could not open its log would be a worse fault than the one
    this is here to help diagnose.

    Returns:
        The path being written to, or ``None`` if it couldn't be opened.
    """
    from logging.handlers import RotatingFileHandler
    try:
        path = log_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Two files of a megabyte: enough to hold the run a professor is
        # reporting, and small enough to be worth nobody's attention.
        handler = RotatingFileHandler(
            path, maxBytes=1_000_000, backupCount=1, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"
        ))
        root = logging.getLogger()
        # The traceback behind a reference code is logged at ERROR, but the
        # lines leading up to it are the ones that say what was being done, and
        # those are INFO. A log that starts at the exception explains nothing.
        if root.level > logging.INFO or root.level == logging.NOTSET:
            root.setLevel(logging.INFO)
        root.addHandler(handler)
        return path
    except OSError as e:
        logging.warning("Could not open the log file, so this run is not being "
                        "kept anywhere but this window: %s", e)
        return None


def _restart_into_the_new_code() -> None:
    """Replace this process with a fresh one, running the same command.

    Used after installing a plugin and after updating the sandbox. Both put
    new program code on disk that this process cannot start using, for the
    same underlying reason: Python has already read what it is running.

    The same argv, under the same interpreter, so whatever was typed —
    a port, an address — is what comes back. main.py's handover to the
    sandbox's own environment has already happened and marks itself done in
    the environment, which os.execv carries across, so this does not set off a
    second one.

    Nothing is returned because nothing comes back: on success this call does
    not return at all. If it fails, the server carries on running the code it
    already had, which is the safe way to fail — the new code is on disk
    either way and the next ordinary start will find it.
    """
    sandbox = str(Path(__file__).resolve().parents[3] / "main.py")
    try:
        os.execv(sys.executable, [sys.executable, sandbox] + sys.argv[1:])
    except OSError as e:
        logging.error(
            "The new code is in place but this process could not restart "
            "into it (%s). It will be used the next time the sandbox "
            "starts.", e)
        # Carrying on with the old code, so carrying on taking work too.
        _job_store.reopen()


def run_server(host: str, port: int) -> None:
    """Start the local web interface and keep it running until it is told to stop.

    It stops on Ctrl-C in the window it was started from, on the Quit button,
    or when the launcher asks it to (see ``stopping.py``).

    Args:
        host: The network address to listen on. ``127.0.0.1`` (the default)
              means only this computer can reach it; anything else requires a
              passphrase to be set first (``webui set-passphrase``).
        port: The port to listen on.
    """
    import uvicorn
    written_to = start_logging_to_a_file()
    if written_to is not None:
        print(f"Keeping a log at {written_to}")
    app = create_app(host)
    # A few seconds for requests still being answered to finish, then stop
    # anyway: a browser tab can hold a request open for as long as it likes,
    # and the launcher is waiting for the port to be free.
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port,
                                           timeout_graceful_shutdown=5))
    # Where the Quit button and the launcher find it — see stopping.stop_soon().
    app.state.server = server
    server.run()
