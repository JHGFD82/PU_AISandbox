"""Helpers for language registration, professor configuration, and API key lookup.

This module is the starting point for two things plugin developers commonly need:
registering the languages their plugin supports (via ``register_language``) and
looking up a professor's API credentials at runtime (via ``get_api_key``).
Professor configuration and model pricing are kept separate — pricing lives in
``src/models/``.
"""

import argparse
import re
from dataclasses import dataclass

from .errors import CLIError

# Language registry — starts empty; populated by plugins at import time via
# register_language().  The framework needs this dict and the parser functions
# here (argparse type= hooks must be importable from src), but the *entries*
# are entirely the responsibility of each language plugin.
LANGUAGE_MAP: dict[str, str] = {}

# Tracks which codes were registered by plugins.
_PLUGIN_LANGUAGES: set[str] = set()


@dataclass(frozen=True)
class SettingField:
    """One optional ``settings.toml`` value that a plugin or core feature knows how to use.

    Lets ``--show-config`` and the ``settings`` command list every optional
    value in the project without hard-coding plugin-specific knowledge —
    each plugin declares its own by calling ``register_setting()`` once at
    import time, the same way it calls ``register_language()`` to add a
    language.

    Attributes:
        key: The dotted path the value lives at in ``settings.toml``
             (e.g. ``'webui.session_secret'``).
        set_with: The command that sets this value, when one exists — e.g.
              ``'webui set-passphrase'`` for a value that has to be hashed.
              ``None``, the ordinary case, means it is changed by opening
              ``settings.toml`` (or on the web interface's settings page).
              Declared by whoever owns the setting, so that listing them does
              not mean core knowing which plugin needs a command.
    label: A short, plain-English description shown next to it in
               ``--show-config`` (e.g. ``'Session signing secret'``).
        section: A group heading used to cluster related values when they're
                 displayed (e.g. ``'Web UI plugin'``).
        secret: Whether the value is sensitive. When ``True``, only whether
                it is set is ever shown — never the value itself.
    """

    key: str
    label: str
    section: str = "Other"
    secret: bool = False
    set_with: str | None = None


# Populated by plugins (and core) at import time via register_setting().
_SETTING_FIELDS: dict[str, SettingField] = {}


def register_setting(
    key: str, label: str, *, section: str = "Other", secret: bool = False,
    set_with: str | None = None,
) -> None:
    """Declare an optional ``settings.toml`` value so it shows up in ``--show-config`` and ``settings list``.

    Call this once, at import time, for every optional value a plugin reads
    — mirroring how ``register_language()`` works for languages. Without it,
    someone running ``--show-config`` would have no way to discover an
    optional setting exists short of reading that plugin's source code.

    Args:
        key: The dotted path the value lives at in ``settings.toml``
             (e.g. ``'webui.session_secret'``).
        label: A short, plain-English description of what the setting is for.
        section: A group heading for display purposes (e.g.
                 ``'Web UI plugin'``). Defaults to ``'Other'``.
        secret: Set to ``True`` if the value is sensitive — an API key, a
                password, a signing secret — so its value is never printed
                or echoed back, only whether it's currently set. Defaults to
                ``False``.
        set_with: The command that sets it, if it needs one — a value that is
                  hashed or generated cannot simply be typed into the file.
                  Leave it out for anything a person can write themselves,
                  which is nearly everything.
    """
    _SETTING_FIELDS[key] = SettingField(
        key=key, label=label, section=section, secret=secret, set_with=set_with,
    )


def get_registered_settings() -> list[SettingField]:
    """Return every optional ``settings.toml`` value registered so far, grouped by section for display."""
    return sorted(_SETTING_FIELDS.values(), key=lambda f: (f.section, f.key))


def register_language(code: str, name: str) -> None:
    """Make a new language available for use in translate and transcribe commands.

    Plugins call this once at startup to declare which languages they support.
    After registration, the short code (e.g. ``'jp'``) can be typed on the
    command line and will be resolved to its full name (e.g. ``'Japanese'``)
    before being sent to the AI service.

    Args:
        code: The short code the user types on the command line (e.g. ``'jp'``,
              ``'zh'``, ``'en'``). Stored in lowercase regardless of how it is
              passed in.
        name: The full language name forwarded to the AI service
              (e.g. ``'Japanese'``, ``'Chinese'``, ``'English'``).
    """
    code = code.lower()
    LANGUAGE_MAP[code] = name
    _PLUGIN_LANGUAGES.add(code)


# A netID is letters and digits, nothing else. Princeton issues them in no
# single fixed shape — most are a couple of letters followed by a couple of
# digits, and most are eight characters or fewer, but neither is guaranteed,
# so neither is enforced here. What *is* enforced is the part the sandbox
# depends on: a netID contains nothing that means something special to a
# filesystem, so it can be used as a file or folder name exactly as typed.
_NETID_RE = re.compile(r"^[a-z0-9]+$")


def normalize_netid(value: str) -> str:
    """Check that something looks like a netID and return it in its standard form.

    A netID is the university username a person signs in with — ``jh43``,
    for example. The sandbox uses it as the one name for a person: it picks
    the right API key, names their usage file, and labels their spending in
    reports.

    Capital letters are accepted and folded to lower case, so ``JH43`` and
    ``jh43`` are the same person rather than two people with separate
    running totals. Surrounding spaces are ignored, since they are almost
    always a copy-and-paste artefact.

    Args:
        value: The netID as typed, on the command line or in ``settings.toml``.

    Returns:
        The netID in lower case, safe to use directly as a file or folder
        name.

    Raises:
        CLIError: If it is empty or contains anything other than letters and
                  digits — a space, a dot, a slash. The message says what was
                  wrong, because the usual cause is a display name being
                  entered where a netID was wanted.
    """
    candidate = value.strip().lower()
    if not candidate:
        raise CLIError(
            "A netID is required, but nothing was given. A netID is the "
            "university username someone signs in with, such as 'jh43'."
        )
    if not _NETID_RE.match(candidate):
        raise CLIError(
            f"'{value}' doesn't look like a netID. A netID is the university "
            "username someone signs in with — letters and digits only, such "
            "as 'jh43'. If you meant to give a person's full name, that goes "
            "in the 'name' field instead; the netID is what identifies them."
        )
    return candidate


# What the web interface puts in front of a language the person typed in
# themselves instead of choosing from the list, so it can't be mistaken for one
# of the short codes ("other:Latin", never plain "latin").
CUSTOM_LANGUAGE_PREFIX = "other:"
_CUSTOM_LANGUAGE_MAX_LENGTH = 60
# Letters of any alphabet, digits, spaces and the few marks a language's name
# uses ("Ancient Greek", "Norwegian (Bokmål)", "Chinese, Classical"). Nothing
# that could run on to a second line or change what the instruction says.
_CUSTOM_LANGUAGE_RE = re.compile(r"^[\w][\w ,.'()\-]*$")


class TypedLanguageName(str):
    """A language's full name that was typed in by hand rather than taken from the list.

    It behaves exactly like the plain name; the difference is only that the
    command dispatcher can tell nobody registered it, so no language extension
    was ever written for it.
    """


def resolve_language_field(value: object, label: str = "language") -> str:
    """Turn what the web form sent for a language into the name the AI is asked to use.

    The form sends either one of the short codes from the list (``'jp'``) or a
    language the person typed in themselves, written ``'other:Latin'``. Either
    way the answer is the full name, e.g. ``'Japanese'`` or ``'Latin'``.

    Args:
        value: What the form sent for this language box.
        label: What to call the box in an error message (``'source language'``).

    Returns:
        The language's full name.

    Raises:
        CLIError: If it is blank, is a code nothing has registered, or a typed
            name is empty, too long, or holds anything but letters, digits,
            spaces and ``, . ' ( ) -``.
    """
    text = str(value or "").strip()
    if text.lower().startswith(CUSTOM_LANGUAGE_PREFIX):
        raw = text[len(CUSTOM_LANGUAGE_PREFIX):]
        name = " ".join(raw.split())
        if not name:
            raise CLIError(f"Type the name of the {label}, or choose one from the list.")
        # Checked before tidying the spaces, which would turn a line break into
        # an ordinary space and let a second line through.
        if (len(name) > _CUSTOM_LANGUAGE_MAX_LENGTH or not raw.isprintable()
                or not _CUSTOM_LANGUAGE_RE.match(name)):
            raise CLIError(
                f"'{name[:_CUSTOM_LANGUAGE_MAX_LENGTH]}' can't be used as a {label}. Use just the "
                "language's name (for example 'Latin' or 'Ancient Greek'), under "
                f"{_CUSTOM_LANGUAGE_MAX_LENGTH} characters, with only letters, spaces and , . ' ( ) -."
            )
        return name
    code = text.lower()
    if code not in LANGUAGE_MAP:
        raise CLIError(f"Invalid {label} '{value}'. Use one of: {_language_keys_str()}.")
    return LANGUAGE_MAP[code]


def _language_keys_str() -> str:
    """Return a human-readable list of valid language keys derived from LANGUAGE_MAP."""
    return ', '.join(sorted(LANGUAGE_MAP.keys()))


def _command_line_language(token: str, label: str) -> str:
    """Check one language typed on the command line; return its code, or ``other:<name>``.

    A listed code comes back lower-cased (``'JP'`` -> ``'jp'``). A language
    typed in by name (``other:Latin``) comes back with its capital letters
    kept, since a name is not a code. Anything wrong is reported the way the
    command line reports wrong arguments.

    Raises:
        argparse.ArgumentTypeError: If the code is not registered, or the
            typed name can't be used.
    """
    token = token.strip()
    try:
        name = resolve_language_field(token, label)
    except CLIError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    if token.lower().startswith(CUSTOM_LANGUAGE_PREFIX):
        return CUSTOM_LANGUAGE_PREFIX + name
    return token.lower()


def _split_language_pair(value: str) -> tuple[str, str] | None:
    """Split ``source-target`` into its two halves, or return None if it isn't a pair.

    A typed-in name may itself contain hyphens (``other:Anglo-Norman-en``), so
    the split is made at the hyphen before ``other:`` when the destination is
    typed in, and at the last hyphen when only the source is.
    """
    lower = value.lower()
    i = lower.find("-other:")
    if i != -1:
        return value[:i], value[i + 1:]
    if "-" not in value:
        return None
    if lower.startswith(CUSTOM_LANGUAGE_PREFIX):
        source, _, target = value.rpartition("-")
        return source, target
    parts = value.split("-")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(
            f"Invalid language pair '{value}'. Use source-target format, e.g. jp-en or zh-en."
        )
    return parts[0], parts[1]


def parse_single_language_code(value: str) -> str:
    """Validate a language code typed on the command line and return its full name.

    Used by the argument parser for transcribe and OCR commands, which accept a
    single target language: a listed code (``jp``) or a language typed in by
    name (``other:Latin``). If the code is not recognised, an error message is
    shown to the user directly in the terminal.

    Args:
        value: The short language code typed by the user (e.g. ``'jp'``,
               ``'zh'``, ``'en'``).

    Returns:
        The full language name for that code (e.g. ``'Japanese'``, ``'Chinese'``,
        ``'English'``), ready to be passed to the AI service.

    Raises:
        argparse.ArgumentTypeError: If the code is not in the list of languages
            registered by the installed plugins. The error message lists all
            valid codes.
    """
    token = _command_line_language(value, "language")
    name = resolve_language_field(token)
    return TypedLanguageName(name) if token.startswith(CUSTOM_LANGUAGE_PREFIX) else name


def parse_language_code(value: str) -> str | tuple[str, str]:
    """Validate a language argument typed on the command line and return it in a form the service layer can use.

    Accepts two formats depending on the command:

    - **Single code** (``'en'``, ``'jp'``) — used for OCR and transcription,
      where only a target language is needed. Returns the full language name
      (e.g. ``'English'``).
    - **Hyphen-separated pair** (``'jp-en'``, ``'zh-en'``) — used for
      translation, where a source and target language are both required. Returns
      a two-item tuple of short codes (e.g. ``('jp', 'en')``). Each plugin's
      ``run()`` method resolves these codes to full names before passing them to
      the service layer.

    Either side may instead be a language no plugin knows, typed in by name as
    ``other:Latin`` (quote it if it has a space: ``"other:Ancient Greek-en"``).
    A typed-in pair comes back with that side written ``other:Latin``, which
    ``resolve_language_field()`` turns into the name.

    Args:
        value: The language argument as typed on the command line
               (e.g. ``'jp'`` or ``'jp-en'``).

    Returns:
        Either a full language name string (single-code path) or a
        ``(source_code, target_code)`` tuple (pair path).

    Raises:
        argparse.ArgumentTypeError: If any code in the value is not registered,
            if a pair contains more than two parts, or if source and target are
            the same language.
    """
    value = value.strip()

    # Hyphen-separated pair — e.g. "jp-en"
    pair = _split_language_pair(value)
    if pair is not None:
        source_code = _command_line_language(pair[0], "source language")
        target_code = _command_line_language(pair[1], "target language")
        if source_code.lower() == target_code.lower():
            raise argparse.ArgumentTypeError("Source and target languages cannot be the same.")
        return source_code, target_code

    # Single code → OCR path (returns full name)
    token = _command_line_language(value, "language")
    name = resolve_language_field(token)
    return TypedLanguageName(name) if token.startswith(CUSTOM_LANGUAGE_PREFIX) else name



def load_professor_config() -> dict[str, dict[str, str]]:
    """Read everyone configured on this installation and return them as a lookup table.

    Reads from ``settings.toml`` (see ``src/settings_store.py``). The lookup
    table is keyed by netID — the university username, e.g. ``'jh43'`` —
    which is also what gets typed on the command line, so a typed name can
    be looked up here directly.

    Returns:
        A dictionary where each key is a netID and each value is a
        sub-dictionary with the keys ``'name'`` (display name, for showing
        to people), ``'key'`` (primary API key value), ``'backup_key'``
        (backup API key value, or ``None``), and ``'netid'`` (same as the
        outer key). Returns an empty dictionary if nobody is configured.
    """
    from . import (
        settings_store,  # deferred: settings_store imports normalize_netid from here
    )
    return settings_store.get_professors()


def get_api_key(netid: str) -> tuple[str, str]:
    """Look up someone's API key (the private credential that grants access to the AI service).

    Tries their primary key first, then falls back to the backup key if the
    primary is not set.

    Looked up by netID only. A display name is *not* accepted, even though
    it once was: two ways of naming the same person is how one person's
    spending ended up recorded under two different names, and a netID is
    already the one identifier the university guarantees is unique.

    Args:
        netid: The netID as typed on the command line (e.g. ``'jh43'``).
               Capitalisation doesn't matter.

    Returns:
        A two-item tuple of ``(api_key, display_name)`` where ``api_key`` is
        the credential string read from ``settings.toml`` and ``display_name`` is
        the person's full name as configured (e.g. ``'Jeff Heller'``), for
        showing in messages.

    Raises:
        ValueError: If the netID is not configured, or if neither their
                    primary nor backup API key is set.
        CLIError: If *netid* isn't shaped like a netID at all.
    """
    netid = normalize_netid(netid)
    professors = load_professor_config()

    prof_config = professors.get(netid)
    if prof_config is None:
        if professors:
            known = ", ".join(
                f"{n} ({c['name']})" for n, c in sorted(professors.items())
            )
            error_msg = (
                f"No one with the netID '{netid}' is configured.\n"
                f"Configured netIDs: {known}\n\n"
                f"To add someone: python main.py settings add-professor"
            )
        else:
            error_msg = (
                "No one is configured yet.\n"
                "Add someone with: python main.py settings add-professor\n"
                "(or by hand — see templates/settings.template for the format)"
            )
        raise ValueError(error_msg)

    primary_key = prof_config.get('key')
    if primary_key:
        return primary_key, prof_config['name']

    backup_key = prof_config.get('backup_key')
    if backup_key:
        print(f"Warning: Using backup API key for {prof_config['name']}")
        return backup_key, prof_config['name']

    # Not "add-professor": they are already added, which is exactly why there
    # is nothing to add. That command refuses a netID it already knows;
    # direct the person to edit the existing entry instead.
    raise ValueError(
        f"No API key is set for {prof_config['name']} ({netid}).\n"
        "Their key can be added in either of these places:\n"
        "  • the web interface: python main.py webui serve, then Settings\n"
        f"  • settings.toml, by hand, under [professors.{netid}] as key = \"...\""
    )

