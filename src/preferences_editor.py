"""Lets a person adjust their own ``preferences.toml`` through a form instead of a text editor.

``preferences.toml`` is where somebody's own adjustments live: a different list
of models, a longer pause between retries, a bigger font. Editing it by hand
works, until it doesn't — a setting written without the ``[section]`` line above
it, or a list missing its closing bracket, makes the file unreadable, and the
sandbox then fails to start parts of itself. A form can't make either mistake,
because it writes the file and the person only ever supplies a value.

This module is the part that has no screen: it works out what can be adjusted
(everything the package and each installed plugin ships a default for — the same
gathering ``src/shared_settings.py`` uses to build a group's shared file),
what each setting is currently set to and which layer decided that, whether a
proposed value is acceptable, and how to write it down or take it back out.

The layers, lowest first, are the same everywhere in the sandbox: what the
package or plugin ships, then the group's shared settings file if there is one,
then ``preferences.toml``. A person's own preference has the last word, so
saving one here is allowed even where the group has chosen a value — the
inventory says so, so a form can warn that it is going against the group.

Nothing here needs to know which plugins exist. A plugin makes its settings
adjustable by shipping a ``settings.toml`` with them in it, as it already does.
"""

from __future__ import annotations

import json
import math
import tomllib
from pathlib import Path
from typing import Any, Optional

from .max_tokens import ModelMaximum, read_max_tokens
from .plugin_preferences import live_line, set_live, unset_live
from .shared_settings import inventory, split_line

# What kind of value a setting holds, which decides what a form shows for it and
# what counts as acceptable. Worked out from the shipped default, because that
# is the one place every setting is guaranteed to have a value of the right
# shape; "max_tokens" is the one setting whose shape the default doesn't give
# away, since the shipped value is a number but the word "max" is also allowed.
YES_NO = "yes_no"
WHOLE_NUMBER = "whole_number"
NUMBER = "number"
TEXT = "text"
LIST = "list"
MAX_TOKENS = "max_tokens"
# A shape a form can't offer (a table, a list of numbers). Shown, not editable.
OTHER = "other"


def _value_of(toml_text: str) -> Any:
    """Return what a value written as TOML text means, or ``None`` if it isn't valid TOML."""
    try:
        return tomllib.loads(f"v = {toml_text}")["v"]
    except (tomllib.TOMLDecodeError, KeyError):
        return None


def _kind_of(key: str, default: Any) -> str:
    """Say what kind of value a setting holds, from its name and its shipped default."""
    if key == "max_tokens":
        return MAX_TOKENS
    if isinstance(default, bool):
        return YES_NO
    if isinstance(default, int):
        return WHOLE_NUMBER
    if isinstance(default, float):
        return NUMBER
    if isinstance(default, str):
        return TEXT
    if isinstance(default, list) and all(isinstance(item, str) for item in default):
        return LIST
    return OTHER


def _toml_text(value: Any) -> str:
    """Write a checked value the way TOML spells it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_text(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def check_value(key: str, default: Any, proposed: Any) -> str:
    """Decide whether a proposed value is acceptable for a setting, and spell it for the file.

    The same rules the sandbox applies when it reads a settings file, so a value
    refused here is one that would have stopped something working — and a value
    accepted here is one that loads. A response length is a whole number or the
    word "max" (``read_max_tokens()``, which the loader uses), and a list of
    models can't be empty or hold blanks (the rule ``required_models()`` applies
    on loading). Everything else must be the same sort of thing as the shipped
    value: a number where a number is expected, text where text is expected.

    Args:
        key: The setting's name, e.g. ``'max_tokens'``.
        default: The shipped value, which says what sort of value it is.
        proposed: What the person typed or chose. A form sends yes/no settings
                  as true/false, lists as lists, and everything else as the text
                  in the box, so numbers arrive as text and are read here.

    Returns:
        The value as TOML text, ready to write after ``key =``.

    Raises:
        ValueError: If it isn't acceptable. The message is a plain sentence
                    saying what is wrong and what is allowed, fit to show as it
                    stands.
    """
    kind = _kind_of(key, default)

    if kind == YES_NO:
        if isinstance(proposed, bool):
            return _toml_text(proposed)
        raise ValueError("This one is either on or off.")

    if kind == MAX_TOKENS:
        if isinstance(proposed, str):
            # Quotes are part of how a settings file spells the word, not of
            # the word; someone typing them (straight or curly) means "max".
            proposed = proposed.strip().strip("\"'“”‘’").strip()
        try:
            checked = read_max_tokens(proposed)
        except ValueError as error:
            raise ValueError(str(error)) from None
        return '"max"' if isinstance(checked, ModelMaximum) else str(checked)

    if kind in (WHOLE_NUMBER, NUMBER):
        text = str(proposed).strip()
        if isinstance(proposed, bool) or not text:
            raise ValueError("This needs a number.")
        try:
            number: int | float = int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                raise ValueError(f"'{text}' is not a number.") from None
            if kind == WHOLE_NUMBER:
                raise ValueError(f"This needs a whole number, without a decimal point; '{text}' has one.") from None
        if not math.isfinite(number):
            raise ValueError(f"'{text}' is not a number this setting can use.")
        if number < 0:
            raise ValueError("This can't be less than zero.")
        return _toml_text(float(number) if kind == NUMBER else number)

    if kind == TEXT:
        if not isinstance(proposed, str) or not proposed.strip():
            raise ValueError("This can't be left empty.")
        return _toml_text(proposed.strip())

    if kind == LIST:
        items = proposed
        if isinstance(items, str):
            # One per line, or separated by commas: whichever the person found
            # natural. Model names don't contain either.
            items = [part for line in items.splitlines() for part in line.split(",")]
        if not isinstance(items, list):
            raise ValueError("This needs a list, with one entry on each line.")
        cleaned = [item.strip() for item in items if isinstance(item, str) and item.strip()]
        if not cleaned:
            raise ValueError(
                "This list can't be empty. Without at least one entry there is "
                "nothing for the sandbox to use."
            )
        return _toml_text(cleaned)

    raise ValueError("This setting can only be changed by editing preferences.toml directly.")


def _read_error(path: Optional[Path]) -> Optional[str]:
    """Return why a preferences file can't be read, or ``None`` if it can (or isn't there)."""
    if path is None or not path.exists():
        return None
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        return str(error)
    return None


def preferences_problem(preferences: Optional[Path]) -> Optional[str]:
    """Return a plain-English account of why preferences.toml can't be read, or ``None`` if it's fine.

    Worth asking before offering to edit it: a file that doesn't read is the
    very thing this form exists to prevent, and adding to one makes it harder,
    not easier, to find what is wrong.
    """
    why = _read_error(preferences)
    if why is None:
        return None
    return (
        f"Your preferences file can't currently be read ({why}). Until that is "
        "put right, nothing in it applies. Changes can't be made here until it "
        "can be read — open it in a text editor and look at the line it names, "
        "or delete the file to go back to the defaults."
    )


def preference_inventory(
    plugins_dir: Path,
    package_defaults: Path,
    shared: Optional[Path],
    preferences: Optional[Path],
) -> list:
    """List every adjustable setting with what it is set to and who decided that.

    Args:
        plugins_dir: The folder the installed plugins live in. Each plugin with
                     a ``settings.toml`` contributes its settings.
        package_defaults: The package's own ``settings.default.toml``.
        shared: The group's shared settings file, if one is in use and exists.
        preferences: This person's ``preferences.toml``, if there is one.

    Returns:
        One entry per section, as ``inventory()`` gives them, with each setting
        carrying these in addition to its ``key`` and ``explanation``:

        * ``kind`` — what sort of value it holds (see the constants above).
        * ``editable`` — False for a shape a form can't offer.
        * ``default`` — the value the package or plugin ships.
        * ``shared`` — the group's value, or ``None`` if the group hasn't
          decided it.
        * ``preference`` — this person's value, or ``None`` if they haven't.
        * ``value`` — what is in effect: the last of those three that exists.
        * ``source`` — ``'preference'``, ``'shared'`` or ``'default'``, which of
          them that is.

        Values are ordinary JSON values (a number, text, true/false, or a list),
        not TOML text.
    """
    sections = inventory(plugins_dir, package_defaults, existing=shared)
    for section in sections:
        described = []
        for setting in section["settings"]:
            key = setting["key"]
            default = _value_of(setting["default"])
            group = _value_of(setting["value"]) if setting["chosen"] else None
            line = live_line(preferences, section["section"], key) if preferences else None
            own = _value_of(split_line(line)[0]) if line is not None else None

            kind = _kind_of(key, default)
            source, value = "default", default
            if setting["chosen"]:
                source, value = "shared", group
            # A line in the file that says what the layer beneath already says
            # (the file may have been started from a template that spells out
            # the defaults) changes nothing, so it isn't presented as the
            # person's own choice.
            if own is not None and own != value:
                source, value = "preference", own
            else:
                own = None
            described.append({
                "key": key,
                "explanation": setting["explanation"],
                "kind": kind,
                "editable": kind != OTHER,
                "default": default,
                "shared": group,
                "preference": own,
                "value": value,
                "source": source,
            })
        section["settings"] = described
    return sections


def _find(plugins_dir: Path, package_defaults: Path, section: str, key: str) -> Any:
    """Return the shipped default of one setting, or raise if no such setting is offered.

    Refusing anything not on offer is what stops this being a way to write
    arbitrary lines into the file: only a setting the package or an installed
    plugin actually ships can be set, and only under the section it ships in.
    """
    for entry in inventory(plugins_dir, package_defaults):
        if entry["section"] != section:
            continue
        for setting in entry["settings"]:
            if setting["key"] == key:
                return _value_of(setting["default"])
    raise ValueError(f"'{key}' in '{section}' is not a setting that can be adjusted here.")


def save_preference(
    preferences: Path,
    plugins_dir: Path,
    package_defaults: Path,
    section: str,
    key: str,
    proposed: Any,
) -> None:
    """Record a person's own value for a setting in their preferences file.

    Everything else in the file — other settings, the explanations written above
    them, anything the person wrote themselves — is left exactly as it was.
    Checked before anything is written, and the result is read back afterwards;
    if it didn't come out as intended the file is put back as it was. The one
    outcome ruled out is a preferences file that no longer reads.

    Args:
        preferences: This person's ``preferences.toml``. Created if absent.
        plugins_dir: The folder the installed plugins live in.
        package_defaults: The package's own ``settings.default.toml``.
        section: The section the setting is in, e.g. ``'translation'``.
        key: The setting's name.
        proposed: The value the person chose; see ``check_value()``.

    Raises:
        ValueError: If the setting isn't one that can be adjusted, the value
                    isn't acceptable, or the existing file can't be read. The
                    message is fit to show to the person.
        OSError: If the file can't be written.
    """
    default = _find(plugins_dir, package_defaults, section, key)
    text = check_value(key, default, proposed)
    problem = preferences_problem(preferences)
    if problem:
        raise ValueError(problem)

    before = preferences.read_text(encoding="utf-8") if preferences.exists() else None
    set_live(preferences, section, key, text)

    after = _read_error(preferences)
    wrote = None
    if after is None:
        wrote = tomllib.loads(preferences.read_text(encoding="utf-8")).get(section, {}).get(key)
    if after is not None or wrote != _value_of(text):
        _restore(preferences, before)
        raise ValueError(
            "That value could not be saved safely, so nothing was changed. "
            "Your preferences file is as it was."
        )


def reset_preference(
    preferences: Path,
    plugins_dir: Path,
    package_defaults: Path,
    section: str,
    key: str,
) -> bool:
    """Take a person's own value for a setting out, so what lies beneath it applies again.

    That is the group's value where the group's shared file decides it, and
    otherwise the value the package or plugin ships. The explanation above the
    setting stays, and the setting goes back to being on offer, commented out.

    Args:
        preferences: This person's ``preferences.toml``.
        plugins_dir: The folder the installed plugins live in.
        package_defaults: The package's own ``settings.default.toml``.
        section: The section the setting is in.
        key: The setting's name.

    Returns:
        Whether the person had set it. False means there was nothing to remove.

    Raises:
        ValueError: If it isn't an adjustable setting, or the file can't be read.
        OSError: If the file can't be written.
    """
    default = _find(plugins_dir, package_defaults, section, key)
    problem = preferences_problem(preferences)
    if problem:
        raise ValueError(problem)
    if not preferences.exists():
        return False
    before = preferences.read_text(encoding="utf-8")
    removed = unset_live(preferences, section, key, f"{key} = {_toml_text(default)}")
    if removed and _read_error(preferences) is not None:
        _restore(preferences, before)
        raise ValueError(
            "That could not be undone safely, so nothing was changed. "
            "Your preferences file is as it was."
        )
    return removed


def _restore(path: Path, text: Optional[str]) -> None:
    """Put a file back as it was before an edit, or remove it if there was none."""
    from .file_writing import write_in_one_step

    if text is None:
        path.unlink(missing_ok=True)
    else:
        write_in_one_step(path, text)
