"""Citations plugin settings.

Defaults come from this plugin's own ``settings.toml``. Anyone can override any
of them without touching that file — a shared settings file, then
``preferences.toml``, apply on top, in that order. See ``plugin_settings()`` in
``src/settings.py``.

The model list has no fallback in this file, for the reason given in
``required_models()``: a list of models is what needs changing when a provider
retires something, and a second copy here would drift out of step silently.
"""

from src.runtime.model_role import ModelRole
from src.settings import plugin_settings, required_models

_citations = plugin_settings(__file__, "citations_command")["citations_command"]

# Which models turn citations into footnotes, in order of preference. Named
# rather than left to the sandbox, because without a preference the choice falls
# to the cheapest model in the catalog, and a footnote with an invented
# publisher is not a saving.
CITATIONS_STYLE = _citations.get("style", "chicago")

CITATIONS_ROLE = ModelRole(
    models=required_models(
        _citations, "models", where="[citations_command] in plugins/citations/settings.toml",
    ),
)
