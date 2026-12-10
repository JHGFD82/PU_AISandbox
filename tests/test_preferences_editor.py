"""Tests for src/preferences_editor.py — adjusting preferences.toml from a form.

The point of the form is that a person cannot write a file the sandbox then
fails to load, so most of what is checked here is refusals, and that a refusal
leaves the file exactly as it was.
"""

import tomllib
from pathlib import Path

import pytest

from src.preferences_editor import (
    check_value, preference_inventory, preferences_problem,
    reset_preference, save_preference,
)

PLUGIN = """\
[widgets]
# Which models to use, best first.
models = ["gpt-4o", "gpt-4o-mini"]
max_tokens = 4000   # How long an answer may be
temperature = 0.5   # How adventurous
workers = 2         # How many at once
label = "plain"     # A name
verbose = false     # Say more
"""


@pytest.fixture
def world(tmp_path):
    plugins = tmp_path / "plugins"
    (plugins / "widget").mkdir(parents=True)
    (plugins / "widget" / "settings.toml").write_text(PLUGIN)
    defaults = tmp_path / "settings.default.toml"
    defaults.write_text("[retry]\nmax_retries = 10   # How many tries\n")
    preferences = tmp_path / "preferences.toml"
    return plugins, defaults, preferences


def _inventory(world, shared=None):
    plugins, defaults, preferences = world
    return preference_inventory(plugins, defaults, shared, preferences)


def _setting(inventory, section, key):
    return next(
        s for entry in inventory if entry["section"] == section
        for s in entry["settings"] if s["key"] == key
    )


class TestWhatIsOffered:
    def test_package_and_plugin_settings_are_both_listed(self, world):
        sections = {entry["section"] for entry in _inventory(world)}
        assert sections == {"retry", "widgets"}

    def test_each_setting_carries_the_explanation_its_author_wrote(self, world):
        found = _setting(_inventory(world), "widgets", "models")
        assert found["explanation"] == "Which models to use, best first."
        assert _setting(_inventory(world), "widgets", "workers")["explanation"] == "How many at once"

    def test_kinds_follow_the_shipped_value(self, world):
        inv = _inventory(world)
        kinds = {key: _setting(inv, "widgets", key)["kind"] for key in
                 ("models", "max_tokens", "temperature", "workers", "label", "verbose")}
        assert kinds == {"models": "list", "max_tokens": "max_tokens", "temperature": "number",
                         "workers": "whole_number", "label": "text", "verbose": "yes_no"}

    def test_untouched_means_the_default_is_in_effect(self, world):
        found = _setting(_inventory(world), "widgets", "workers")
        assert (found["source"], found["value"], found["preference"]) == ("default", 2, None)


class TestWhereAValueComesFrom:
    def test_the_persons_own_value_wins(self, world):
        world[2].write_text("[widgets]\nworkers = 7\n")
        found = _setting(_inventory(world), "widgets", "workers")
        assert (found["source"], found["value"], found["default"]) == ("preference", 7, 2)

    def test_a_shared_file_decides_what_the_person_has_not(self, world, tmp_path):
        shared = tmp_path / "shared.toml"
        shared.write_text("[widgets]\nworkers = 4\n")
        found = _setting(_inventory(world, shared), "widgets", "workers")
        assert (found["source"], found["value"], found["shared"]) == ("shared", 4, 4)

    def test_the_person_still_has_the_last_word_over_the_group(self, world, tmp_path):
        shared = tmp_path / "shared.toml"
        shared.write_text("[widgets]\nworkers = 4\n")
        world[2].write_text("[widgets]\nworkers = 9\n")
        found = _setting(_inventory(world, shared), "widgets", "workers")
        assert (found["source"], found["value"], found["shared"]) == ("preference", 9, 4)

    def test_a_line_that_repeats_the_default_is_not_the_persons_choice(self, world):
        world[2].write_text("[widgets]\nworkers = 2\n")
        setting = _setting(_inventory(world), "widgets", "workers")
        assert setting["source"] == "default" and setting["preference"] is None

    def test_a_commented_offer_is_not_a_decision(self, world):
        world[2].write_text("[widgets]\n# workers = 7\n")
        assert _setting(_inventory(world), "widgets", "workers")["source"] == "default"


class TestWhatIsAcceptable:
    @pytest.mark.parametrize("proposed, written", [
        ("max", '"max"'), ("MAX", '"max"'), ("8000", "8000"), (8000, "8000"),
    ])
    def test_a_response_length_is_a_number_or_max(self, proposed, written):
        assert check_value("max_tokens", 4000, proposed) == written

    @pytest.mark.parametrize("typed", ['"max"', "\u201cmax\u201d", "'max'"])
    def test_quotes_around_max_are_forgiven(self, typed):
        assert check_value("max_tokens", 4000, typed) == '"max"'

    @pytest.mark.parametrize("proposed", ["", "lots", "0", "-5", "2.5", True])
    def test_anything_else_for_a_response_length_is_refused(self, proposed):
        with pytest.raises(ValueError):
            check_value("max_tokens", 4000, proposed)

    def test_a_list_of_models_is_one_per_line(self):
        assert check_value("models", ["a"], "gpt-4o\n  gpt-4o-mini \n\n") == '["gpt-4o", "gpt-4o-mini"]'

    @pytest.mark.parametrize("proposed", ["", "\n \n", [], [""], 5])
    def test_a_list_of_models_cannot_be_empty(self, proposed):
        with pytest.raises(ValueError, match="empty|list"):
            check_value("models", ["a"], proposed)

    def test_a_whole_number_setting_refuses_a_decimal(self):
        with pytest.raises(ValueError, match="whole number"):
            check_value("workers", 2, "2.5")

    def test_a_decimal_setting_takes_a_whole_number_as_a_decimal(self):
        assert check_value("temperature", 0.5, "1") == "1.0"

    @pytest.mark.parametrize("proposed", ["nan", "inf", "-1", "abc", ""])
    def test_numbers_must_be_usable(self, proposed):
        with pytest.raises(ValueError):
            check_value("temperature", 0.5, proposed)

    def test_yes_no_wants_true_or_false(self):
        assert check_value("verbose", False, True) == "true"
        with pytest.raises(ValueError):
            check_value("verbose", False, "yes")

    def test_text_cannot_be_blank_and_is_quoted_safely(self):
        with pytest.raises(ValueError):
            check_value("label", "x", "  ")
        text = check_value("label", "x", 'say "hi"\nthere # not a comment')
        assert tomllib.loads(f"v = {text}")["v"] == 'say "hi"\nthere # not a comment'


class TestSaving:
    def _save(self, world, section, key, value):
        plugins, defaults, preferences = world
        save_preference(preferences, plugins, defaults, section, key, value)

    def test_saved_under_the_right_section_and_reads_back(self, world):
        self._save(world, "widgets", "workers", "6")
        self._save(world, "retry", "max_retries", "3")
        assert tomllib.loads(world[2].read_text()) == {
            "widgets": {"workers": 6}, "retry": {"max_retries": 3},
        }

    def test_the_file_is_created_when_there_is_none(self, world):
        assert not world[2].exists()
        self._save(world, "widgets", "label", "fancy")
        assert tomllib.loads(world[2].read_text()) == {"widgets": {"label": "fancy"}}

    def test_comments_and_other_content_survive(self, world):
        world[2].write_text("# my notes\n[widgets]\n# workers = 2\nlabel = \"mine\"  # keep\n")
        self._save(world, "widgets", "workers", "6")
        text = world[2].read_text()
        assert "# my notes" in text and 'label = "mine"  # keep' in text
        assert tomllib.loads(text)["widgets"] == {"label": "mine", "workers": 6}

    def test_a_refused_value_changes_nothing(self, world):
        world[2].write_text("[widgets]\nworkers = 3\n")
        with pytest.raises(ValueError):
            self._save(world, "widgets", "workers", "lots")
        assert world[2].read_text() == "[widgets]\nworkers = 3\n"

    def test_only_settings_that_are_offered_can_be_written(self, world):
        with pytest.raises(ValueError, match="not a setting"):
            self._save(world, "widgets", "invented", "1")
        with pytest.raises(ValueError, match="not a setting"):
            self._save(world, "elsewhere", "workers", "1")
        assert not world[2].exists()

    def test_a_file_that_cannot_be_read_is_not_added_to(self, world):
        world[2].write_text("[widgets\nworkers = 3\n")
        with pytest.raises(ValueError, match="can't currently be read"):
            self._save(world, "widgets", "workers", "4")
        assert world[2].read_text() == "[widgets\nworkers = 3\n"

    def test_a_setting_under_a_commented_heading_is_given_a_real_one(self, world):
        """The offers are all under commented headings; saving must not leave a heading-less key."""
        world[2].write_text("# [widgets]\n# workers = 2\n")
        self._save(world, "widgets", "workers", "4")
        assert tomllib.loads(world[2].read_text()) == {"widgets": {"workers": 4}}


class TestResetting:
    def _reset(self, world, section, key):
        plugins, defaults, preferences = world
        return reset_preference(preferences, plugins, defaults, section, key)

    def test_the_persons_value_is_removed_and_the_default_applies(self, world):
        plugins, defaults, preferences = world
        save_preference(preferences, plugins, defaults, "widgets", "workers", "6")
        assert self._reset(world, "widgets", "workers") is True
        assert "workers" not in tomllib.loads(preferences.read_text()).get("widgets", {})
        assert _setting(_inventory(world), "widgets", "workers")["source"] == "default"

    def test_with_a_group_value_beneath_it_that_one_applies_again(self, world, tmp_path):
        plugins, defaults, preferences = world
        shared = tmp_path / "shared.toml"
        shared.write_text("[widgets]\nworkers = 4\n")
        save_preference(preferences, plugins, defaults, "widgets", "workers", "9")
        self._reset(world, "widgets", "workers")
        assert _setting(_inventory(world, shared), "widgets", "workers")["value"] == 4

    def test_resetting_what_was_never_set_is_harmless(self, world):
        assert self._reset(world, "widgets", "workers") is False
        assert not world[2].exists()

    def test_other_settings_are_untouched(self, world):
        plugins, defaults, preferences = world
        save_preference(preferences, plugins, defaults, "widgets", "workers", "6")
        save_preference(preferences, plugins, defaults, "widgets", "label", "x")
        self._reset(world, "widgets", "workers")
        assert tomllib.loads(preferences.read_text())["widgets"] == {"label": "x"}

    def test_an_unreadable_file_is_refused(self, world):
        world[2].write_text("[widgets\n")
        with pytest.raises(ValueError):
            self._reset(world, "widgets", "workers")


class TestProblems:
    def test_a_readable_or_missing_file_has_no_problem(self, world):
        assert preferences_problem(world[2]) is None
        world[2].write_text("[widgets]\n")
        assert preferences_problem(world[2]) is None
        assert preferences_problem(None) is None

    def test_an_unreadable_file_is_described(self, world):
        world[2].write_text("[widgets\n")
        assert "can't currently be read" in preferences_problem(world[2])


class TestTheShippedSettings:
    """What is on offer in the real package, so a new setting can't be offered unusably."""

    ROOT = Path(__file__).resolve().parent.parent

    def test_every_shipped_value_can_be_saved_as_it_is(self, tmp_path):
        inv = preference_inventory(
            self.ROOT / "plugins", self.ROOT / "settings.default.toml", None, None,
        )
        assert inv
        target = tmp_path / "preferences.toml"
        for entry in inv:
            for setting in entry["settings"]:
                if not setting["editable"]:
                    continue
                save_preference(
                    target, self.ROOT / "plugins", self.ROOT / "settings.default.toml",
                    entry["section"], setting["key"], setting["default"],
                )
        assert tomllib.loads(target.read_text())
