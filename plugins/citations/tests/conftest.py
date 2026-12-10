"""Pytest set-up for the citations plugin's tests: files its modules under the names its code imports them by (see tests/plugin_modules.py)."""

from functools import partial
from pathlib import Path

from tests.plugin_modules import register

_register = partial(register, Path(__file__).resolve().parent.parent)

# Same order plugin.py uses: the settings first, so the service can read its role.
_register("pu_plugin.citations.settings", "src/settings.py")
_register("_pu_citations_footnotes", "src/footnotes.py")
_register("src.services.citation_service", "src/services/citation_service.py")
