"""Reads and writes the model catalog file, and answers questions about individual models.

The model catalog (``model_catalog.json``, in the folder this person keeps
their own files in — see ``src/paths.py``) is the single source of truth for
which AI models are available, what they cost per token, and what special
capabilities or limitations each one has. Functions in this module load that
file, look up pricing and properties for a given model, and save any changes
back to disk.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..file_writing import write_in_one_step
from ..max_tokens import MaxTokens, ModelMaximum, number_behind


MODEL_CATALOG_FILE = "model_catalog.json"

# The parameters that shape how varied a model's wording is. Grouped because
# providers treat them as a set: a model that refuses one generally refuses all
# of them.
_SAMPLING_FIELDS: tuple = ("temperature", "top_p", "frequency_penalty", "presence_penalty")

# Two ways of writing the same thing. A model's quirks belong under ``rejects``
# (request fields it won't accept) and ``prefers`` (fields needing a value
# other than the usual one), which is what the sandbox learns into and what the
# catalog template ships. A catalog may instead spell some of them as
# individual flags, which are read and understood as the equivalent entry —
# the two below map a flag onto every field it stands for.
_FLAGS_MEANING_REJECTED: dict = {
    "fixed_parameters": _SAMPLING_FIELDS,
    "omit_sampling_params": _SAMPLING_FIELDS,
}

# In-memory cache: populated on first load, invalidated whenever the catalog
# is written.  Eliminates repeated file-descriptor opens during parallel
# translation where each worker would otherwise call load_model_catalog() for
# every API call.
#
# The cache is keyed on the resolved file path plus a "has this file changed?"
# stamp, so that:
#   a) test fixtures that redirect get_model_catalog_path() to a tmp file get
#      a fresh read automatically.
#   b) any writer (including test helpers that bypass save_model_catalog) that
#      modifies the file on disk invalidates the cache.
#
# The stamp combines modification time in nanoseconds with file size. Two
# quick writes can share a timestamp, especially on filesystems with coarse
# time resolution. Including the size makes an unnoticed change less likely.
_catalog_cache: Optional[Dict[str, Any]] = None
_catalog_cache_path: Optional[Path] = None
_catalog_cache_stamp: Optional[tuple[int, int]] = None


def get_model_catalog_path() -> Path:
    """Return the model catalog file, wherever this installation keeps it."""
    from ..paths import model_catalog_path
    return model_catalog_path()


def _file_change_stamp(path: Path) -> Optional[tuple[int, int]]:
    """Return a small value that changes whenever *path*'s contents change.

    Used to decide whether the cached catalog is still current. The value is
    the file's last-modified time (in nanoseconds) paired with its size in
    bytes; comparing it against the previously recorded value answers "has
    this file been rewritten since we last read it?" without re-reading and
    re-parsing the whole file.

    Args:
        path: The file to inspect.

    Returns:
        A ``(modified_time_ns, size_in_bytes)`` pair, or ``None`` if the file
        can't be inspected at all (most often because it doesn't exist yet).
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def load_model_catalog() -> Dict[str, Any]:
    """Read the model catalog file and return its contents.

    To avoid re-opening the file on every API call during a long translation
    job, the result is kept in memory after the first read and reused for the
    rest of the session (caching). The remembered copy is discarded and the
    file re-read whenever its modification time or size has changed since the
    last read, so hand-edits to ``model_catalog.json`` take effect on the next
    call — including while a long-running process such as the web interface is
    already up.

    Returns:
        A dictionary with two top-level keys: ``'config'`` (global settings
        such as pricing unit and monthly limit) and ``'models'`` (per-model
        pricing and capability flags).

    Raises:
        FileNotFoundError: If ``model_catalog.json`` does not exist.
            The error message explains how to create it from the template.
        ValueError: If the file contains invalid JSON or is missing required
            sections.
    """
    global _catalog_cache, _catalog_cache_path, _catalog_cache_stamp

    catalog_file = get_model_catalog_path()
    current_stamp = _file_change_stamp(catalog_file)

    if (
        _catalog_cache is not None
        and _catalog_cache_path == catalog_file
        and _catalog_cache_stamp == current_stamp
    ):
        return _catalog_cache


    if not catalog_file.exists():
        # The template ships with the package; the catalog belongs to the
        # person and lives wherever their extras folder is, so the two are
        # no longer siblings and the path can't be derived from the other.
        from ..paths import template_path
        template_file = template_path("model_catalog.template.json")
        error_msg = (
            f"No model catalog found at {catalog_file}.\n"
            "Setup creates this for you — run it once:\n"
            "  python main.py settings setup\n"
            f"(The starting point it copies from is {template_file}, if you "
            "would rather put it there yourself.)"
        )
        logging.error(error_msg)
        raise FileNotFoundError(error_msg)

    try:
        with open(catalog_file, "r") as f:
            config = json.load(f)
    except json.JSONDecodeError as e:
        error_msg = f"Invalid JSON in model catalog file {catalog_file}: {e}"
        logging.error(error_msg)
        raise ValueError(error_msg) from e

    if "config" not in config:
        error_msg = f"Model catalog file {catalog_file} missing required 'config' section."
        logging.error(error_msg)
        raise ValueError(error_msg)

    if "models" not in config:
        error_msg = f"Model catalog file {catalog_file} missing required 'models' section."
        logging.error(error_msg)
        raise ValueError(error_msg)

    # No check that there are any models. An empty catalog is an ordinary
    # state — a freshly set-up copy has none until somebody adds the ones their
    # institution offers — and objecting here would make adding the first one
    # impossible, since adding reads the file before writing it. The complaint
    # belongs where a model is actually needed: see no_models_message().


    # Deliberately records the stamp taken *before* the file was read, not a
    # fresh one. If the file changed while we were reading it, the stamp we
    # store is already out of date, so the next call re-reads — one wasted
    # read, which is the harmless direction. Re-stamping here would instead
    # pair the new stamp with possibly-older contents and cache them.
    _catalog_cache = config
    _catalog_cache_path = catalog_file
    _catalog_cache_stamp = current_stamp
    return config


def save_model_catalog(config: Dict[str, Any]) -> None:
    """Write an updated model catalog to disk and clear the in-memory cache.

    The file is written completely to a temporary location before replacing
    the live catalog, so a crash or power loss mid-write can never leave a
    partially written file behind (atomic write). The in-memory cache is
    cleared so the next read picks up the new contents.

    Args:
        config: The complete catalog dictionary to save, in the same structure
                returned by ``load_model_catalog()`` — a dict with ``'config'``
                and ``'models'`` keys.
    """
    global _catalog_cache
    _catalog_cache = None  # Invalidate before write so any concurrent reader re-reads
    write_in_one_step(get_model_catalog_path(), json.dumps(config, indent=2))


def no_models_message() -> str:
    """Explain that no models are set up, and what to do about it.

    Said in one place because it is said from several: resolving a model to
    send to, listing what is available, and anywhere else that needs a model
    and finds none.

    Returns:
        The explanation, naming both ways to add one and where to find out
        which to add.
    """
    return (
        "There are no models set up yet, so there is nothing to send this to.\n\n"
        "Add one on the web interface's Settings page, under Models — type a "
        "name like 'openai/gpt-4o' and it will look up the price and work out "
        "what the model can do.\n\n"
        "Which models you can use depends on your institution's AI sandbox. "
        "Princeton's are listed in its own documentation; check there for the "
        "current names.\n\n"
        f"They are recorded in {get_model_catalog_path()}, which you can also "
        "edit by hand."
    )


def get_available_models() -> List[str]:
    """Return the models this installation can use, which may be none.

    A reader, and only that. Listing what exists and needing something to send
    to are different questions: a settings page showing an empty list is doing
    its job, while a chat turn with nothing to send to is not. The complaint
    lives with the second — see ``resolve_model()``.
    """
    return list(load_model_catalog()["models"].keys())


# Routes that carry another company's models. Everywhere else the part before
# the slash in a model's ``portkey_id`` is the company itself — including for a
# company nobody here has heard of yet.
_RESELLING_ROUTES = {"azure-ai", "azure-openai", "vertex-ai", "bedrock", "openrouter"}


def _endpoint_and_name(model: str) -> tuple:
    """Split a model's name into the endpoint it runs on and its name there.

    Args:
        model: The model's name as the catalog or a conversation holds it —
               ``'claude-haiku-4-5'``, or ``'my_mac_studio:qwen3.8:27b-mlx'``
               for one on this installation's own endpoints.

    Returns:
        ``(endpoint, name)``. ``endpoint`` is ``None`` for a sandbox model, and
        ``name`` is then the model's name unchanged. Worked out from the
        catalog entry where there is one. Otherwise a name with a colon in it
        is taken to be an endpoint's, named by the part before the colon: the
        built-in service names none of its models that way, and a model an
        endpoint has stopped listing — or an endpoint since taken out of the
        settings — still ran there.
    """
    models = load_model_catalog()["models"]
    entry = models.get(model)
    if isinstance(entry, dict) and entry.get("endpoint"):
        return str(entry["endpoint"]), str(entry.get("model") or model.split(":", 1)[-1])
    if ":" in model and entry is None:
        in_front, _, rest = model.partition(":")
        return in_front, rest
    return None, model


def endpoint_label(api_name: str) -> str:
    """Return the name an endpoint goes by in lists, given its name in the settings.

    Args:
        api_name: The endpoint's table name, as in ``[endpoints.my_mac_studio]``.

    Returns:
        Its ``name`` setting (``'My Mac Studio'``) if it has one, and the table
        name otherwise.
    """
    from .. import settings

    return str((settings.ENDPOINTS.get(api_name) or {}).get("name") or api_name)


def model_endpoint(model: str) -> Optional[str]:
    """Return the name of the endpoint a model runs on, or ``None`` for a sandbox model.

    Args:
        model: The model's name, as the catalog or a conversation holds it.

    Returns:
        The endpoint's name as lists show it (see ``endpoint_label()``).
    """
    api_name, _ = _endpoint_and_name(model)
    return endpoint_label(api_name) if api_name else None


def model_company(model: str) -> str:
    """Return the company that made a model, wherever it runs.

    Asked of OpenRouter's public list of models (see ``src/models/makers.py``),
    which knows the company behind every family of models, so a company added
    later names itself without any change here. A model on one of this
    installation's own endpoints is looked up by its name there, which is
    usually its family's name with a size after it.

    Two things are consulted before and after that list:

    - An ``owner`` written in the model's catalog entry by hand is always used
      as it is, for a model the list gets wrong or doesn't know.
    - Failing the list, the route recorded in the model's ``portkey_id`` — the
      part before the slash — is used, unless that route resells other
      companies' models (Azure and Vertex carry OpenAI's, Anthropic's and
      Meta's alike), which would file the model under the shop instead of the
      maker.

    Args:
        model: The model's catalog key (e.g. ``'claude-haiku-4-5'``, or
               ``'my_mac_studio:qwen3.8:27b-mlx'``).

    Returns:
        The company's name. ``'Other'`` only when nothing at all is known.
    """
    from . import makers

    entry = load_model_catalog()["models"].get(model)
    if isinstance(entry, dict) and entry.get("owner"):
        return str(entry["owner"])
    _, name = _endpoint_and_name(model)
    found = makers.model_maker(name)
    if found:
        return found
    route = ""
    if isinstance(entry, dict):
        route = str(entry.get("portkey_id", "")).split("/")[0].strip().lower()
    if route and route not in _RESELLING_ROUTES:
        return makers.maker_named(route) or route
    return "Other"


def model_owner(model: str) -> str:
    """Return whose model this is, for grouping a list of them.

    A model on one of this installation's own endpoints is grouped under that
    endpoint's name, since what somebody choosing it needs to know is that it
    runs there. Every other model is grouped under the company that made it —
    see ``model_company()``.

    Args:
        model: The model's catalog key (e.g. ``'claude-haiku-4-5'``).

    Returns:
        A name to group under. ``'Other'`` only when nothing at all is known.
    """
    return model_endpoint(model) or model_company(model)


def models_in_reading_order() -> List[str]:
    """Return every model in the catalog, in the order a person would look for them.

    Alphabetical, ignoring capitals. Plain alphabetical order puts every capital
    letter before every small one, so a single model named with a capital —
    ``Llama-3.3-70B-Instruct`` among twenty-seven lower-case names — sits alone
    at the top of the list, above everything, for no reason a reader could see.

    Use this wherever a list of models is shown to somebody so all lists
    follow the same ordering.

    Returns:
        The model names, ordered for reading. Anywhere the order does not
        matter — checking whether a model exists, working out the cheapest —
        use ``get_available_models()``.
    """
    return sorted(get_available_models(), key=str.lower)


def get_model_pricing(model: str) -> Dict[str, float]:
    """Return the input and output cost rates for a model from the catalog.

    If the requested model is not in the catalog, falls back to
    ``gpt-4o-mini`` pricing and logs a warning. This prevents a missing entry
    from halting a job, though the cost estimate will be approximate.

    Args:
        model: The model name exactly as it appears in ``model_catalog.json``
               (e.g. ``'gpt-4o'``, ``'gpt-4o-mini'``).

    Returns:
        A dictionary with at minimum ``'input'`` and ``'output'`` keys whose
        values are the cost per pricing unit (see ``get_pricing_unit()``).

    Raises:
        ValueError: If the model is not in the catalog and no other model there
                    carries a price that could stand in for it.
    """
    config = load_model_catalog()
    models = config["models"]

    if model not in models:
        # Priced against the cheapest model rather than a named stand-in, so
        # this keeps working when whichever model used to be named here is
        # retired. It is a guess either way — the point is only that a call
        # already made gets recorded rather than lost.
        stand_in = cheapest_model()
        if stand_in is not None:
            logging.warning(
                f"Model {model} is not in the catalog, so its cost cannot be worked out "
                f"exactly. Recording it at {stand_in}'s rates instead; add {model} to "
                "model_catalog.json for accurate figures."
            )
            return models[stand_in]
        available_models = list(models.keys())
        error_msg = (
            f"Model '{model}' is not in the model catalog, and no other model there has "
            f"a price to stand in for it. "
            f"Available models: {available_models}. "
            "Please update your model catalog file."
        )
        logging.error(error_msg)
        raise ValueError(error_msg)

    return models[model]


def get_pricing_unit() -> int:
    """Get the pricing unit from the model catalog config."""
    config = load_model_catalog()
    return config["config"]["pricing_unit"]


def get_monthly_limit() -> float:
    """Get the monthly spending limit from the model catalog config."""
    config = load_model_catalog()
    return config["config"]["monthly_limit"]


def model_supports_vision(model: str) -> bool:
    """Check whether a model can accept images as part of a request.

    Models that support vision can be used for OCR and image translation.
    The capability is controlled by the ``supports_vision`` flag in
    ``model_catalog.json``. Returns ``False`` for any model not in the
    catalog.

    Args:
        model: The model name to check (e.g. ``'gpt-4o'``).

    Returns:
        ``True`` if the model's catalog entry has ``"supports_vision": true``,
        ``False`` otherwise.
    """
    config = load_model_catalog()
    models = config["models"]

    if model not in models:
        logging.warning(
            f"'{model}' is not in the model catalog, so it is treated as unable to "
            "read images."
        )
        return False

    return models[model].get("supports_vision", False)


def get_vision_capable_models() -> List[str]:
    """Get list of models that support vision/image processing."""
    config = load_model_catalog()
    return [
        model for model, details in config["models"].items()
        if details.get("supports_vision", False)
    ]


def cannot_read_images_message(model: str) -> str:
    """Explain why a model was not sent an image, and what to do about it.

    Said only once ``model_supports_vision()`` has already answered no: this
    explains that answer rather than reaching it, and would misdescribe a model
    that can read images.

    Said in one place because it is said from several — transcription and
    image translation both refuse this work — and because the reason is not
    always the same. A model can have been tested and found unable to read
    images, or simply never have been asked, and those two call for different
    things from the person reading the message: the first for a different
    model, the second for one command.

    Args:
        model: The model's name as the catalog holds it. For a model on one of
               this installation's own endpoints that includes the endpoint and
               the colon, as in ``'my_cluster:llama-3-70b'``.

    Returns:
        The explanation, in three parts: what is known about this model, what
        to do about it, and which models can read images instead.
    """
    entry = load_model_catalog()["models"].get(model)
    entry = entry if isinstance(entry, dict) else None
    tested = str(entry.get("last_tested") or "")[:10] if entry else ""

    if entry is None:
        what_is_known = (
            f"'{model}' is not in the model catalog, so there is no record of whether "
            "it can read images, and it is treated as though it cannot."
        )
    elif tested:
        what_is_known = (
            f"'{model}' was tested on {tested} and could not read the image it was "
            "sent, so it is not used for work that needs one."
        )
    else:
        what_is_known = (
            f"Nobody has found out yet whether '{model}' can read images, so it is "
            "treated as though it cannot. A model that was added automatically "
            "starts that way: neither the pricing service the sandbox reads nor an "
            "endpoint's own list of models says either way."
        )

    if tested:
        what_to_do = (
            "If that has changed — a newer version of the model, or a different one "
            f"now running under the same name — run 'python main.py settings "
            f"test-model {model}' to test it again, or press Test beside it on the "
            "web interface's Settings page."
        )
    else:
        what_to_do = (
            f"To find out, run 'python main.py settings test-model {model}', or press "
            "Test beside it on the web interface's Settings page. If you already know "
            f"it can read images, open {get_model_catalog_path()} and set "
            '"supports_vision": true on its entry.'
        )

    # In reading order, like every other list of models shown to somebody —
    # see models_in_reading_order().
    able = sorted(get_vision_capable_models(), key=str.lower)
    instead = (
        "Models that can read images: " + ", ".join(able) + "."
        if able
        else "No model in the catalog can read images yet."
    )
    return f"{what_is_known}\n\n{what_to_do}\n\n{instead}"


def get_model_system_role(model: str) -> str:
    """Return the role label the model expects for system-level instructions.

    Most models accept a ``"system"`` role for the instruction message at the
    start of a conversation. Some newer reasoning models require the label
    ``"developer"`` instead and reject requests that use ``"system"``. This
    looks the answer up so each model receives the form it expects.

    Args:
        model: The model name to look up (e.g. ``'gpt-4o'``, ``'gpt-5'``).

    Returns:
        ``'system'`` for most models, or whatever the model's ``prefers``
        entry names — ``'developer'`` in practice. ``'system'`` for a model
        that isn't in the catalog.
    """
    role = model_preferences(model).get("system_role")
    return role if isinstance(role, str) and role else "system"


def model_max_tokens_field(model: str) -> str:
    """Return the name this model wants for the response-length cap.

    Most models call it ``max_tokens``. Some reasoning models reject that name
    and require ``max_completion_tokens`` instead — the same setting, spelled
    differently. Returning the name rather than a yes-or-no answer keeps the
    caller from having to know which two names the question is between.

    Not to be confused with ``get_model_max_completion_tokens()``, which
    answers how *long* the response may be. This one answers what to call it.

    Args:
        model: The model name to look up (e.g. ``'gpt-4o'``, ``'gpt-5'``).

    Returns:
        ``'max_tokens'`` or ``'max_completion_tokens'``.
    """
    preferred = model_preferences(model).get("max_tokens_field")
    return "max_completion_tokens" if preferred == "max_completion_tokens" else "max_tokens"


def model_accepts_sampling_params(model: str) -> bool:
    """Check whether a model will accept being told how varied its wording should be.

    Most models take ``temperature`` and ``top_p``. Some reasoning models
    reject them outright, and some provider routes reject them even where the
    model itself would not. Either way the answer is the same — leave them out
    — so there is one question here rather than two nearly-identical ones.

    Args:
        model: The model name to check (e.g. ``'gpt-4o'``).

    Returns:
        ``False`` if the model is known to refuse any of the sampling
        parameters, ``True`` otherwise (including for a model that isn't in
        the catalog, which is the optimistic default: a refusal teaches the
        catalog the answer, see ``record_rejected_field()``).
    """
    rejected = model_rejected_fields(model)
    return not any(field in rejected for field in _SAMPLING_FIELDS)


def _with_quirks_gathered(entry: Any) -> Any:
    """Return one model's catalog entry with its quirks gathered under two keys.

    A model's awkwardnesses are described by ``rejects`` (request fields it
    won't accept) and ``prefers`` (fields that need a value other than the
    usual one). A catalog may instead spell some of them as individual flags —
    ``fixed_parameters``, ``omit_sampling_params``, ``use_max_completion_tokens``
    and ``system_role``. Both are understood; this turns the second into the
    first so that nothing further down has to check two places.

    Args:
        entry: One value from the catalog's ``models`` section. Anything that
               isn't a dictionary is handed back untouched — a hand-edited file
               can contain surprises, and this is not the place to complain
               about them.

    Returns:
        An entry whose quirks are all under ``rejects`` and ``prefers``, with
        the individual flags removed. Where both spellings are present the
        ``rejects``/``prefers`` entry wins, since that is the one the sandbox
        learns into and therefore the more recent answer.
    """
    if not isinstance(entry, dict):
        return entry

    raw_rejects = entry.get("rejects")
    raw_prefers = entry.get("prefers")
    rejects: dict = dict(raw_rejects) if isinstance(raw_rejects, dict) else {}
    prefers: dict = dict(raw_prefers) if isinstance(raw_prefers, dict) else {}
    flags_seen = False

    for flag, fields in _FLAGS_MEANING_REJECTED.items():
        if entry.get(flag):
            flags_seen = True
            for field in fields:
                rejects.setdefault(field, f"catalog: {flag}")

    if entry.get("use_max_completion_tokens"):
        flags_seen = True
        prefers.setdefault("max_tokens_field", "max_completion_tokens")

    role = entry.get("system_role")
    if isinstance(role, str) and role:
        flags_seen = True
        prefers.setdefault("system_role", role)

    if not flags_seen:
        return entry

    gathered = {
        key: value for key, value in entry.items()
        if key not in _FLAGS_MEANING_REJECTED
        and key not in ("use_max_completion_tokens", "system_role")
    }
    if rejects:
        gathered["rejects"] = rejects
    if prefers:
        gathered["prefers"] = prefers
    return gathered


def model_preferences(model: str) -> dict[str, Any]:
    """Return the values this model needs in place of the usual ones.

    Where ``model_rejected_fields()`` lists what a model won't accept at all,
    this lists what it accepts only in a particular form — which name it wants
    for the response-length cap, what to call the system message's role. The
    distinction matters: those two were never yes-or-no questions, so recording
    them as flags loses the answer.

    Args:
        model: The model name to look up (e.g. ``'gpt-5'``).

    Returns:
        A dictionary of setting name to value, empty for a model with no
        special needs. Recognised keys are ``'max_tokens_field'`` and
        ``'system_role'``.
    """
    entry = _with_quirks_gathered(load_model_catalog()["models"].get(model, {}))
    preferred = entry.get("prefers") if isinstance(entry, dict) else None
    return dict(preferred) if isinstance(preferred, dict) else {}


def model_rejected_fields(model: str) -> dict[str, str]:
    """Return the request fields this model has told us it will not accept.

    Providers differ over which optional pieces of a request they allow, and
    there is no way to know in advance — one route accepts a field another
    refuses outright. Rather than keep a hand-written list of every quirk,
    the sandbox learns each one the first time a provider objects and records
    it here, so later requests leave that field out from the start.

    Args:
        model: The model name to check (e.g. ``'mistral-small-2503'``).

    Returns:
        A dictionary of field name to the note recorded when it was learned
        (e.g. ``{'stream_options': 'azure-ai, 2026-07-29: Extra inputs are
        not permitted'}``). Empty for a model with nothing known against it,
        which is the normal case.
    """
    entry = _with_quirks_gathered(load_model_catalog()["models"].get(model, {}))
    rejected = entry.get("rejects") if isinstance(entry, dict) else None
    return dict(rejected) if isinstance(rejected, dict) else {}


def record_rejected_field(model_name: str, field: str, reason: str) -> bool:
    """Remember that a model refuses one of the optional fields in a request.

    Called when a provider replies that a particular field is not allowed —
    see ``rejected_request_field()`` in ``src/services/api_errors.py``, which
    reads the field name out of the error. Once recorded, every later request
    for this model leaves that field out (see
    ``BaseService._build_completion_kwargs()``), so the same refusal doesn't
    happen twice.

    The reason is stored alongside the field, dated, so that anyone reading
    ``model_catalog.json`` later can tell what was learned automatically from
    what was set by hand, and judge whether it is still true. Nothing expires
    on its own: if a provider starts accepting the field again, delete the
    entry to have it learned afresh.

    Args:
        model_name: The model's catalog key (e.g. ``'mistral-small-2503'``).
        field: The request field the provider refused (e.g.
               ``'stream_options'``).
        reason: A short description of what the provider said, for the record.

    Returns:
        ``True`` if this is newly recorded, ``False`` if the model isn't in
        the catalog or already had this field recorded (no changes are made
        in either case).
    """
    catalog = load_model_catalog()
    entry = catalog["models"].get(model_name)
    if entry is None:
        return False
    rejected = entry.get("rejects")
    if not isinstance(rejected, dict):
        rejected = {}
    if field in rejected:
        return False
    rejected[field] = f"{datetime.now().strftime('%Y-%m-%d')}: {reason}"
    entry["rejects"] = rejected
    save_model_catalog(catalog)
    logging.warning(
        f"Model '{model_name}' does not accept '{field}' — recorded in the catalog "
        f"so later requests leave it out. Reason given: {reason}"
    )
    return True


def clear_rejected_fields(model_name: str) -> dict[str, str]:
    """Forget what a model was found to refuse, so it is worked out afresh.

    A refusal is remembered for good, on purpose: nothing expires on a
    schedule, because that would bring the original failure back on a schedule
    too. But providers do change — a field refused last spring may be accepted
    now. Clearing the recorded refusal lets the next request test that field
    again without anyone editing ``model_catalog.json`` by hand.

    Forgetting costs one failed request at most: the next call includes the
    field again, and if the provider still objects it is recorded again
    immediately, exactly as it was the first time.

    Args:
        model_name: The model's catalog key (e.g. ``'mistral-small-2503'``).

    Returns:
        What was forgotten — field name to the note recorded when it was
        learned — so the caller can say what it did. Empty if the model had
        nothing recorded against it, or is not in the catalog at all; the file
        is left untouched in both cases.

    Notes:
        Only what was *learned* is forgotten. A quirk written into the catalog
        by hand stays, since nobody's request taught the sandbox that and
        clearing it would quietly undo somebody's decision.
    """
    catalog = load_model_catalog()
    entry = catalog["models"].get(model_name)
    if not isinstance(entry, dict):
        return {}
    learned = entry.get("rejects")
    if not isinstance(learned, dict) or not learned:
        return {}
    forgotten = dict(learned)
    del entry["rejects"]
    save_model_catalog(catalog)
    logging.info(
        "Forgot what '%s' was found to refuse (%s). The next request includes "
        "those fields again.", model_name, ", ".join(sorted(forgotten)),
    )
    return forgotten


def models_with_rejected_fields() -> dict[str, dict[str, str]]:
    """Return every model that has been found to refuse something, and what.

    So that somebody can see what has been learned before deciding whether any
    of it is worth forgetting. Usually empty.
    """
    catalog = load_model_catalog()
    found: dict[str, dict[str, str]] = {}
    for name, entry in catalog["models"].items():
        if isinstance(entry, dict) and isinstance(entry.get("rejects"), dict) and entry["rejects"]:
            found[name] = dict(entry["rejects"])
    return found


def get_model_max_completion_tokens(model: str, default: int) -> int:
    """Return the response-length cap to use for a model, applying any per-model override from the catalog.

    Some models (particularly reasoning models that do internal thinking before
    responding) consume part of the token budget on steps that are not visible
    in the final response. Those models therefore need a larger cap than
    standard models. Setting ``max_completion_tokens`` in the catalog entry
    for such a model overrides the value that would otherwise be used.

    Args:
        model: The model name to look up (e.g. ``'gpt-4o'``).
        default: The cap to use if no per-model override is set in the catalog
                 (e.g. ``4096``).

    Returns:
        The per-model override from the catalog if present, otherwise
        ``default``.
    """
    config = load_model_catalog()
    return config["models"].get(model, {}).get("max_completion_tokens", default)


def get_model_max_output_tokens(model: str) -> Optional[int]:
    """Return the longest answer a model can give, if that has been found out.

    Learned by testing the model (see ``src/models/capabilities.py``), which
    asks for far more than any model can write and reads the limit out of the
    provider's refusal. Not every provider says, so for some models this is
    never known.

    Args:
        model: The model name as the catalog holds it (e.g. ``'gpt-4o'``).

    Returns:
        The most tokens (roughly, words) the model will write in one answer,
        or ``None`` if nobody knows.
    """
    entry = load_model_catalog()["models"].get(model)
    limit = entry.get("max_output_tokens") if isinstance(entry, dict) else None
    return limit if isinstance(limit, int) and limit > 0 else None


def within_output_limit(model: str, max_tokens: int) -> int:
    """Lower a response-length cap to what the model can actually give.

    A request for more than a model's limit is refused outright, so asking
    for 200,000 tokens from a model that writes at most 16,384 would fail.
    Lowering it gets the longest answer there is instead.

    Args:
        model: The model name as the catalog holds it.
        max_tokens: The cap asked for — with ``-M``, a conversation's own
                    setting, or the sandbox's default.

    Returns:
        *max_tokens*, or the model's limit if that is lower. Unchanged when
        the limit isn't known.
    """
    limit = get_model_max_output_tokens(model)
    return min(max_tokens, limit) if limit is not None else max_tokens


def response_cap(model: str, setting: MaxTokens, fallback: Optional[int] = None) -> int:
    """Return the response-length cap a setting means for one particular model.

    A number stands for itself, unless the catalog gives this model a larger
    allowance of its own (see ``get_model_max_completion_tokens()``). "max"
    stands for the longest answer the model can give, where testing has found
    that out, and otherwise for the number behind the "max".

    Args:
        model: The model name as the catalog holds it.
        setting: A response-length setting — a number of tokens, or "max".
        fallback: The number to use for "max" when the model's ceiling isn't
                  known and the "max" carries no number of its own (as with
                  ``-M max``). Ignored otherwise.

    Returns:
        The number of tokens to ask for.

    Raises:
        ValueError: If *setting* is "max", the model's ceiling isn't known,
                    and no number was given to use instead. Reaching this is
                    a mistake in the code, not in anyone's settings.
    """
    if isinstance(setting, ModelMaximum):
        limit = get_model_max_output_tokens(model)
        if limit is not None:
            return limit
        number = number_behind(setting)
        if number is None:
            number = fallback
        if number is None:
            raise ValueError(f"No response length to use for {model} in place of \"max\".")
        return get_model_max_completion_tokens(model, number)
    return get_model_max_completion_tokens(model, setting)




def cheapest_model(require_vision: bool = False) -> Optional[str]:
    """Return the least expensive model in the catalog that can do the job.

    The last resort when nothing a role asked for is left. Cost is the sum of
    what a model charges to read and to write one pricing unit of text (see
    ``get_pricing_unit()``) — a rough ranking rather than a real forecast,
    since the balance of reading to writing differs by task, but enough to
    avoid landing on the most expensive model by accident.

    Args:
        require_vision: Whether the model has to be able to read images.

    Returns:
        The cheapest qualifying model's name, or ``None`` if none qualifies.

    Notes:
        A model whose input and output prices are both zero is treated as
        having no known price and skipped, not as free: that pairing is what an
        unpriced placeholder looks like (the shipped catalog template contains
        one), and letting it win this comparison would quietly make an
        unpriced model the default for everything.
    """
    priced: list[tuple[float, str]] = []
    for name, entry in load_model_catalog()["models"].items():
        if require_vision and not entry.get("supports_vision", False):
            continue
        read, write = entry.get("input"), entry.get("output")
        if not isinstance(read, (int, float)) or not isinstance(write, (int, float)):
            continue
        if read == 0 and write == 0:
            continue
        priced.append((read + write, name))
    if not priced:
        return None
    # Sorted on the name as well as the price so that two equally-priced models
    # always resolve the same way, rather than by whatever order the file
    # happened to be written in.
    return min(priced, key=lambda pair: (pair[0], pair[1]))[1]


def remove_model_from_catalog(model_name: str) -> bool:
    """Delete a model entry from the catalog and save the updated file to disk.

    Used automatically when the system detects that a model is no longer
    accessible through the AI gateway. Logs a warning when the model is
    removed so the change is visible in the run log.

    Args:
        model_name: The exact key of the model to remove, as it appears in
                    ``model_catalog.json`` (e.g. ``'gpt-4o-2024-08-06'``).

    Returns:
        ``True`` if the model was found and removed, ``False`` if the model
        was not present in the catalog (no changes are made in that case).
    """
    catalog = load_model_catalog()
    if model_name not in catalog["models"]:
        return False
    del catalog["models"][model_name]
    save_model_catalog(catalog)
    logging.warning(f"Removed inaccessible model '{model_name}' from catalog.")
    return True


def is_model_access_error(error_message: str) -> bool:
    """Return True if the error message indicates the model is not accessible
    in the Princeton University AI Sandbox (PortKey router cannot find it).
    """
    return "invalid target name found in the query router" in error_message.lower()


def record_sampling_params_rejected(model_name: str) -> bool:
    """Remember that a model won't accept being told how varied its wording should be.

    Called when a provider reports that temperature, top-p and the rest are not
    merely out of range but not accepted at all — see
    ``is_sampling_param_deprecated_error()``. Recorded the same way as any
    other refused field, so there is one list of a model's awkwardnesses rather
    than a separate flag for this particular one.

    Args:
        model_name: The model's catalog key (e.g. ``'gpt-5'``).

    Returns:
        ``True`` if anything was newly recorded, ``False`` if the model isn't
        in the catalog or already refused all of them.
    """
    recorded = False
    for field in _SAMPLING_FIELDS:
        if record_rejected_field(model_name, field, "provider reports it is not accepted"):
            recorded = True
    return recorded


def is_sampling_param_deprecated_error(error_message: str) -> bool:
    """Return True if the error message indicates a model has dropped support
    for temperature/top-p/etc. entirely, rather than merely rejecting an
    out-of-range value.

    Matches the Azure AI gateway's ``` `temperature` is deprecated for this
    model.``` (and the equivalent for other sampling parameters) rather than
    a generic invalid-request error, so this only fires for the specific
    "this model no longer accepts this parameter at all" case.
    """
    msg = error_message.lower()
    if "deprecated for this model" not in msg:
        return False
    return any(
        param in msg for param in ("temperature", "top_p", "top-p", "frequency_penalty", "presence_penalty")
    )
