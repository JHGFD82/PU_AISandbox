"""Tests for src/max_tokens.py — reading a response-length setting."""

import argparse

import pytest

from src.cli import _max_tokens_flag
from src.max_tokens import ModelMaximum, number_behind, read_max_tokens
from src.runtime.ui_action import UiAction
from src.settings import max_tokens_setting


class TestReadMaxTokens:

    @pytest.mark.parametrize("written", ["max", "MAX", " Max "])
    def test_max_in_any_capitals(self, written):
        assert read_max_tokens(written, 4000) == ModelMaximum(4000)

    @pytest.mark.parametrize("written", [4000, "4000"])
    def test_a_whole_number(self, written):
        assert read_max_tokens(written) == 4000

    @pytest.mark.parametrize("written", [0, -5, 2.5, True, "lots", "", None])
    def test_anything_else_is_refused(self, written):
        with pytest.raises(ValueError, match="not a response length"):
            read_max_tokens(written)

    def test_max_prints_as_the_word(self):
        assert str(ModelMaximum(4000)) == "max"
        assert f"Max tokens: {ModelMaximum()}" == "Max tokens: max"

    def test_the_number_behind_a_setting(self):
        assert number_behind(4000) == 4000
        assert number_behind(ModelMaximum(8000)) == 8000
        assert number_behind(ModelMaximum()) is None


class TestMaxTokensSetting:

    def test_left_out_is_the_fallback(self):
        assert max_tokens_setting({}, fallback=4000, where="[x] max_tokens") == 4000

    def test_max_carries_the_fallback(self):
        assert max_tokens_setting({"max_tokens": "max"}, fallback=8000, where="[x] max_tokens") == ModelMaximum(8000)

    def test_a_bad_value_names_where_it_is(self):
        with pytest.raises(ValueError, match=r"\[translation\] max_tokens"):
            max_tokens_setting({"max_tokens": "lots"}, fallback=4000, where="[translation] max_tokens")


class TestDashM:

    def test_max(self):
        assert _max_tokens_flag("max") == ModelMaximum()

    def test_a_number(self):
        assert _max_tokens_flag("2048") == 2048

    def test_anything_else_is_an_argparse_error(self):
        with pytest.raises(argparse.ArgumentTypeError):
            _max_tokens_flag("lots")


class TestUiActionShowsMaxAsTheWord:

    def test_a_max_setting_reaches_the_form_as_max(self):
        action = UiAction(id="x", label="X", command="x",
                          sampling={"max_tokens": ModelMaximum(4000), "temperature": 0.5})
        assert action.sampling == {"max_tokens": "max", "temperature": 0.5}
