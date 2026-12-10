"""The response-length setting, which is either a number or the word "max".

Every model has a ceiling on how long an answer it can write in one go, and
the ceilings differ: 16,384 tokens for one, 128,000 for another. A fixed number
in ``preferences.toml`` is therefore too low for some models and refused by
others. Writing ``max_tokens = "max"`` instead means "as long an answer as
whichever model is doing the work can give".

That ceiling is only known once the model has been tested (``settings
test-model``, which runs automatically the first time a model is used) and the
provider has said what it is. Not every provider says. For a model whose
ceiling nobody knows, "max" falls back to the number the setting would
otherwise have had, so choosing "max" never gets a shorter answer than leaving
the setting alone.

Kept apart from ``src/models/`` on purpose: ``src/settings.py`` reads these
values while it is loading, before the model catalog can safely be imported.
Turning "max" into a number for one particular model is
``response_cap()`` in ``src/models/catalog.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

# The word a person writes, in a settings file or after -M.
MAX_WORD = "max"


@dataclass(frozen=True)
class ModelMaximum:
    """A response-length setting of "max": as long an answer as the model can give.

    Args:
        fallback: The number of tokens to ask for when the model's ceiling
                  hasn't been found out. A setting read from a settings file
                  always carries one (the number that section would otherwise
                  use). ``None`` for ``-M max`` on the command line, where the
                  job's own setting supplies it instead.
    """

    fallback: Optional[int] = None

    def __str__(self) -> str:
        """Show it the way it was written, so a printout says "max" rather than a number."""
        return MAX_WORD


# What a response-length setting can hold: a number of tokens, or "max".
MaxTokens = Union[int, ModelMaximum]


def read_max_tokens(value: object, fallback: Optional[int] = None) -> MaxTokens:
    """Turn what someone wrote for a response-length setting into a number or "max".

    Accepts a whole number above zero, or the word ``max`` in any mix of
    capitals. A number written in quotes (``"8000"``) is accepted too, because
    that is how it arrives from the command line.

    Args:
        value: What was written — from a settings file, or after ``-M``.
        fallback: The number to use instead of "max" for a model whose
                  ceiling isn't known. Only used when *value* is "max".

    Returns:
        The number, or a ``ModelMaximum`` carrying *fallback*.

    Raises:
        ValueError: If *value* is neither. The message says what is allowed,
                    so it can be shown to the person as it stands.
    """
    if isinstance(value, str):
        text = value.strip()
        if text.lower() == MAX_WORD:
            return ModelMaximum(fallback)
        if text.isdigit():
            value = int(text)
    # bool is a kind of int in Python, and "true" is not a length.
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    raise ValueError(
        f"{value!r} is not a response length. Use a whole number of tokens "
        f"(for example 4000), or \"{MAX_WORD}\" for as long an answer as the "
        "model can give."
    )


def number_behind(setting: MaxTokens) -> Optional[int]:
    """Return the plain number a setting stands for when the model's ceiling isn't known.

    Args:
        setting: A response-length setting.

    Returns:
        The number itself, or the fallback a "max" carries (``None`` only for
        ``-M max``).
    """
    return setting.fallback if isinstance(setting, ModelMaximum) else setting
