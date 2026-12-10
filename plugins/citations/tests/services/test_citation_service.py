"""Tests for CitationService (plugins/webui/src/services/citation_service.py, registered as
src.services.citation_service). No real API calls are made; the conventions are those of
test_chat_service.py next to this file.
"""

from unittest.mock import MagicMock, patch

import pytest
from src.services.citation_service import CitationService

from src.errors import CLIError
from src.tracking.token_tracker import TokenUsage


class _Usage:
    prompt_tokens, completion_tokens, total_tokens = 1000, 400, 1400


class _Choice:
    def __init__(self, content, finish_reason):
        self.message = MagicMock(content=content)
        self.finish_reason = finish_reason


class _FakeResponse:
    def __init__(self, content='{"notes": []}', finish_reason="stop", usage=True):
        self.id = "resp-1"
        self.model = "gpt-4o"
        self.usage = _Usage() if usage else None
        self.choices = [_Choice(content, finish_reason)]


def _recorded(model, prompt_tokens, completion_tokens, total_tokens, **_):
    return TokenUsage(model=model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                      total_tokens=total_tokens, timestamp="2026-12-09T00:00:00",
                      input_cost=0.002, output_cost=0.006, total_cost=0.008)


@pytest.fixture
def svc():
    tracker = MagicMock()
    tracker.record_usage.side_effect = _recorded
    return CitationService(api_key="fake-key", token_tracker=tracker)


@pytest.fixture(autouse=True)
def patch_model(monkeypatch):
    monkeypatch.setattr("src.services.base_service.resolve_model", lambda **_: "gpt-4o")
    monkeypatch.setattr("src.services.base_service.maybe_sync_model_pricing", lambda m: None)
    monkeypatch.setattr("src.services.base_service.get_model_max_completion_tokens", lambda m, d: d)


class TestWriteFootnotes:
    def test_returns_the_reply_and_what_it_cost(self, svc):
        with patch.object(svc, "_create_completion", return_value=_FakeResponse('{"notes": []}')):
            result = svc.write_footnotes("Write the footnotes.")
        assert result["content"] == '{"notes": []}'
        assert result["model"] == "gpt-4o"
        assert (result["prompt_tokens"], result["completion_tokens"], result["cost"]) == (1000, 400, 0.008)
        svc.token_tracker.record_usage.assert_called_once()

    def test_the_whole_request_goes_to_the_model_as_one_user_message(self, svc):
        seen = {}

        def fake_create(model, messages, max_tokens, temperature=None, top_p=None, **_):
            seen.update(messages=messages, max_tokens=max_tokens, temperature=temperature)
            return _FakeResponse()

        with patch.object(svc, "_create_completion", side_effect=fake_create):
            svc.write_footnotes("The prompt.")
        assert seen["messages"] == [{"role": "user", "content": "The prompt."}]
        assert seen["max_tokens"] == 12000
        assert seen["temperature"] == 0.2

    def test_a_reply_cut_off_before_the_end_is_an_error_not_a_short_list(self, svc):
        with patch.object(svc, "_create_completion", return_value=_FakeResponse(finish_reason="length")):
            with pytest.raises(CLIError, match="stopped writing before it had finished"):
                svc.write_footnotes("x")

    def test_a_reply_with_no_usage_figures_leaves_the_cost_unknown(self, svc):
        with patch.object(svc, "_create_completion", return_value=_FakeResponse(usage=False)):
            result = svc.write_footnotes("x")
        assert result["cost"] is None and result["prompt_tokens"] is None

    def test_the_users_own_reply_length_setting_is_respected(self):
        tracker = MagicMock()
        tracker.record_usage.side_effect = _recorded
        svc = CitationService(api_key="k", token_tracker=tracker, max_tokens=3000)
        seen = {}

        def fake_create(model, messages, max_tokens, **_):
            seen["max_tokens"] = max_tokens
            return _FakeResponse()

        with patch.object(svc, "_create_completion", side_effect=fake_create):
            svc.write_footnotes("x")
        assert seen["max_tokens"] == 3000
