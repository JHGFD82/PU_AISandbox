"""Tests for src/services/base_service.py — BaseService shared methods.

Covers:
  - _create_completion() all three API branches
  - _record_response_usage() with/without usage data, parallel mode, critical flag
  - _run_with_retry() success, None-result exhaustion, transient retry,
    content-filter retry, non-retryable error, and return_signal_on_error paths
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

import src.models.catalog as catalog_module
from src.max_tokens import ModelMaximum
from src.services.base_service import BaseService
from src.services.api_errors import APISignal


# ---------------------------------------------------------------------------
# Helpers — build a BaseService with all I/O patched out
# ---------------------------------------------------------------------------

def _make_svc(monkeypatch, **kwargs) -> BaseService:
    """Construct a BaseService instance without any real disk/network I/O."""
    monkeypatch.setattr("src.services.base_service.resolve_model", lambda **_: "gpt-4o")
    monkeypatch.setattr("src.services.base_service.maybe_sync_model_pricing", lambda m: None)
    monkeypatch.setattr("src.services.base_service.get_model_max_completion_tokens", lambda m, d: d)
    monkeypatch.setattr("src.services.base_service.model_rejected_fields", lambda m: {})
    monkeypatch.setattr("src.services.base_service.within_output_limit", lambda m, t: t)
    tracker = MagicMock()
    tracker.record_usage.return_value = MagicMock(total_cost=0.001)
    svc = BaseService.__new__(BaseService)
    svc.api_key = "fake"
    svc.professor = "test"
    svc.custom_model = kwargs.get("custom_model", None)
    svc.custom_temperature = kwargs.get("custom_temperature", None)
    svc.custom_top_p = kwargs.get("custom_top_p", None)
    svc.custom_max_tokens = kwargs.get("custom_max_tokens", None)
    svc.token_tracker = tracker
    svc.client = MagicMock()
    svc.system_note = None
    svc.user_note = None
    svc._suppress_inline_print = False
    return svc


# ---------------------------------------------------------------------------
# _create_completion — three API branches
# ---------------------------------------------------------------------------

class TestCreateCompletion:
    """
    model_max_tokens_field()        sampling params in `rejects`   branch
    max_tokens (default)            no                             max_tokens=
    max_completion_tokens           no                             max_completion_tokens= + temp/top_p
    max_completion_tokens           yes                            max_completion_tokens= without temp/top_p
    """

    def _messages(self):
        return [{"role": "user", "content": "hi"}]

    def test_standard_model_uses_max_tokens(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        svc._create_completion("gpt-4o", self._messages(), 512, temperature=0.5, top_p=0.9)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "max_tokens" in call_kwargs.kwargs
        assert "max_completion_tokens" not in call_kwargs.kwargs

    def test_reasoning_model_gets_the_max_completion_tokens_name(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_completion_tokens")
        svc._create_completion("o1", self._messages(), 512, temperature=0.5, top_p=0.9)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "max_completion_tokens" in call_kwargs.kwargs
        assert "max_tokens" not in call_kwargs.kwargs
        assert call_kwargs.kwargs.get("temperature") == 0.5

    def test_fixed_params_model_strips_temperature_and_top_p(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_completion_tokens")
        # All four, because that is what the catalog records as a group — a
        # model that refuses one of these refuses the rest.
        monkeypatch.setattr("src.services.base_service.model_rejected_fields",
                            lambda m: {f: "refused" for f in catalog_module._SAMPLING_FIELDS})
        svc._create_completion("o1-mini", self._messages(), 512, temperature=0.5, top_p=0.9)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "max_completion_tokens" in call_kwargs.kwargs
        assert "temperature" not in call_kwargs.kwargs
        assert "top_p" not in call_kwargs.kwargs

    def test_no_temperature_not_passed_when_none(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        svc._create_completion("gpt-4o", self._messages(), 512)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "temperature" not in call_kwargs.kwargs
        assert "top_p" not in call_kwargs.kwargs

    def test_refused_sampling_params_are_all_left_out(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        # All four, because that is what the catalog records as a group — a
        # model that refuses one of these refuses the rest.
        monkeypatch.setattr("src.services.base_service.model_rejected_fields",
                            lambda m: {f: "refused" for f in catalog_module._SAMPLING_FIELDS})

        svc._create_completion(
            "custom-model",
            self._messages(),
            512,
            temperature=0.2,
            top_p=0.9,
            frequency_penalty=0.3,
            presence_penalty=0.4,
        )
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "temperature" not in call_kwargs.kwargs
        assert "top_p" not in call_kwargs.kwargs
        assert "frequency_penalty" not in call_kwargs.kwargs
        assert "presence_penalty" not in call_kwargs.kwargs


class TestCreateCompletionStream:
    """_create_completion_stream() shares _build_completion_kwargs() with
    _create_completion(), so the model-specific quirks only need re-checking
    for the two stream-specific additions (stream=True, stream_options)."""

    def _messages(self):
        return [{"role": "user", "content": "hi"}]

    def test_sets_stream_true(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        svc._create_completion_stream("gpt-4o", self._messages(), 512)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert call_kwargs.kwargs["stream"] is True

    def test_requests_usage_in_final_chunk(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        svc._create_completion_stream("gpt-4o", self._messages(), 512)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert call_kwargs.kwargs["stream_options"] == {"include_usage": True}

    def test_non_streaming_call_has_no_stream_options(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        svc._create_completion("gpt-4o", self._messages(), 512)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "stream_options" not in call_kwargs.kwargs
        assert call_kwargs.kwargs["stream"] is False

    def test_reasoning_model_gets_the_max_completion_tokens_name_when_streaming(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_completion_tokens")
        svc._create_completion_stream("o1", self._messages(), 512, temperature=0.5, top_p=0.9)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "max_completion_tokens" in call_kwargs.kwargs
        assert "max_tokens" not in call_kwargs.kwargs
        assert call_kwargs.kwargs.get("temperature") == 0.5

    def test_fixed_params_model_strips_temperature_and_top_p_when_streaming(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_completion_tokens")
        # All four, because that is what the catalog records as a group — a
        # model that refuses one of these refuses the rest.
        monkeypatch.setattr("src.services.base_service.model_rejected_fields",
                            lambda m: {f: "refused" for f in catalog_module._SAMPLING_FIELDS})
        svc._create_completion_stream("o1-mini", self._messages(), 512, temperature=0.5, top_p=0.9)
        call_kwargs = svc.client.chat.completions.create.call_args
        assert "temperature" not in call_kwargs.kwargs
        assert "top_p" not in call_kwargs.kwargs

    def test_returns_client_create_return_value(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        fake_stream = iter([MagicMock()])
        svc.client.chat.completions.create.return_value = fake_stream
        result = svc._create_completion_stream("gpt-4o", self._messages(), 512)
        assert result is fake_stream


# ---------------------------------------------------------------------------
# _record_response_usage
# ---------------------------------------------------------------------------

class _Usage:
    prompt_tokens = 10
    completion_tokens = 20
    total_tokens = 30


class _Response:
    def __init__(self, with_usage=True, model="gpt-4o"):
        self.id = "resp-1"
        self.model = model
        self.usage = _Usage() if with_usage else None
        self.choices = []


class TestRecordResponseUsage:

    def test_records_usage_when_present(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        resp = _Response(with_usage=True)
        svc._record_response_usage(resp, "gpt-4o")
        svc.token_tracker.record_usage.assert_called_once()

    def test_warning_when_no_usage(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch)
        resp = _Response(with_usage=False)
        with caplog.at_level(logging.WARNING, logger="root"):
            svc._record_response_usage(resp, "gpt-4o")
        assert "No token usage" in caplog.text
        svc.token_tracker.record_usage.assert_not_called()

    def test_critical_flag_logs_error(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch)
        resp = _Response(with_usage=False)
        with caplog.at_level(logging.ERROR, logger="root"):
            svc._record_response_usage(resp, "gpt-4o", critical=True)
        assert "CRITICAL" in caplog.text

    def test_an_unpriced_reply_is_counted_against_the_month(self, monkeypatch):
        """The tokens were spent and billed; only the sandbox's record is missing."""
        svc = _make_svc(monkeypatch)
        svc._record_response_usage(_Response(with_usage=False), "gpt-4o")
        svc.token_tracker.record_unreported_call.assert_called_once()
        assert svc.token_tracker.record_unreported_call.call_args.args[0] == "gpt-4o"

    def test_the_model_that_answered_is_the_one_recorded(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        svc._record_response_usage(_Response(with_usage=False, model="gpt-4o-2024-08-06"), "gpt-4o")
        assert (svc.token_tracker.record_unreported_call.call_args.args[0]
                == "gpt-4o-2024-08-06")

    def test_a_priced_reply_is_not_counted_as_unpriced(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        svc._record_response_usage(_Response(with_usage=True), "gpt-4o")
        svc.token_tracker.record_unreported_call.assert_not_called()

    def test_counted_whether_or_not_the_caller_called_it_critical(self, monkeypatch):
        """Whether losing the figure is serious changes the log, not the arithmetic."""
        svc = _make_svc(monkeypatch)
        svc._record_response_usage(_Response(with_usage=False), "gpt-4o", critical=True)
        svc.token_tracker.record_unreported_call.assert_called_once()

    def test_an_alternate_endpoint_is_not_counted(self, monkeypatch):
        """Those carry no cost by design, so nothing about them is uncounted.

        Counting one would tell a professor their university bill is understated
        when it is not, and send them to OIT about a call OIT never saw.
        """
        svc = _make_svc(monkeypatch)
        svc.endpoint_name = "my_cluster"
        svc._record_response_usage(_Response(with_usage=False), "llama-3-70b")
        svc.token_tracker.record_unreported_call.assert_not_called()

    def test_parallel_mode_logs_at_debug(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch)
        svc._suppress_inline_print = True
        resp = _Response(with_usage=True)
        with caplog.at_level(logging.DEBUG, logger="root"):
            svc._record_response_usage(resp, "gpt-4o")
        # Token info should appear at DEBUG, not INFO
        debug_records = [r for r in caplog.records if r.levelno == logging.DEBUG and "Tokens used" in r.message]
        assert debug_records

    def test_raises_on_stream_response(self, monkeypatch):
        from collections.abc import Iterator
        svc = _make_svc(monkeypatch)

        class _FakeStream:
            def __iter__(self):
                return iter([])

        _FakeStream()
        # Make it look like an ABCIterator instance
        with patch("src.services.base_service.ABCIterator", Iterator):
            with pytest.raises(AssertionError):
                svc._record_response_usage(iter([]), "gpt-4o")


# ---------------------------------------------------------------------------
# _run_with_retry
# ---------------------------------------------------------------------------

class TestRunWithRetry:

    def test_returns_on_first_success(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        body = MagicMock(return_value="result")
        result = svc._run_with_retry(body, "gpt-4o")
        assert result == "result"
        body.assert_called_once_with(0)

    def test_retries_on_none_result_then_raises(self, monkeypatch):
        """body_fn returning None on every attempt → RuntimeError after MAX_RETRIES."""
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 2)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        body = MagicMock(return_value=None)
        with pytest.raises(RuntimeError, match="returned no content"):
            svc._run_with_retry(body, "gpt-4o")
        assert body.call_count == 2

    def test_retries_on_transient_error(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 3)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        monkeypatch.setattr("src.services.base_service.is_transient_error", lambda e: True)
        calls = []
        def body(attempt):
            calls.append(attempt)
            if attempt < 2:
                raise Exception("503 unavailable")
            return "ok"
        result = svc._run_with_retry(body, "gpt-4o")
        assert result == "ok"
        assert len(calls) == 3

    def test_waits_once_per_retry_at_a_flat_delay(self, monkeypatch):
        """Each retry waits exactly once, for the same length of time.

        Two things used to go wrong together here. The wait doubled after
        every attempt, and the transient-error handler slept before
        ``continue`` on top of the sleep at the top of the loop — so a
        transient failure paid the wait twice per attempt. At the shipped ten
        retries that came to about 77 minutes before the call gave up, 26 of
        them purely the double count. Someone watching a command run is
        better served by a clear failure in under a minute.
        """
        svc = _make_svc(monkeypatch)
        slept: list[float] = []
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 4)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 5.0)
        monkeypatch.setattr("src.services.base_service.time.sleep", slept.append)
        monkeypatch.setattr("src.services.base_service.is_transient_error", lambda e: True)

        def body(attempt):
            raise Exception("503 unavailable")

        with pytest.raises(Exception, match="503 unavailable"):
            svc._run_with_retry(body, "gpt-4o")

        # Four attempts means three gaps between them, not six.
        assert slept == [5.0, 5.0, 5.0]

    def test_flat_delay_also_applies_to_empty_responses(self, monkeypatch):
        """The other retry path — a response with no content — waits the same way."""
        svc = _make_svc(monkeypatch)
        slept: list[float] = []
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 3)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 5.0)
        monkeypatch.setattr("src.services.base_service.time.sleep", slept.append)

        with pytest.raises(RuntimeError, match="returned no content"):
            svc._run_with_retry(MagicMock(return_value=None), "gpt-4o")

        assert slept == [5.0, 5.0]

    def test_raises_non_retryable_error(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 3)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        monkeypatch.setattr("src.services.base_service.is_transient_error", lambda e: False)
        monkeypatch.setattr("src.services.base_service.classify_api_error",
                            lambda e, m: (_ for _ in ()).throw(e))
        def body(attempt):
            raise ValueError("invalid_request")
        with pytest.raises(ValueError, match="invalid_request"):
            svc._run_with_retry(body, "gpt-4o")

    def test_return_signal_on_error_true_returns_signal(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 2)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        monkeypatch.setattr("src.services.base_service.is_transient_error", lambda e: False)
        monkeypatch.setattr("src.services.base_service.classify_api_error",
                            lambda e, m: APISignal.CONTENT_FILTER)
        # content filter on attempt 0 < MAX_RETRIES-1, then exhausted → returns signal
        def body(attempt):
            raise Exception("content_filter")
        result = svc._run_with_retry(body, "gpt-4o", return_signal_on_error=True)
        assert result == APISignal.CONTENT_FILTER


# ---------------------------------------------------------------------------
# _build_image_content_block
# ---------------------------------------------------------------------------

class TestImageContentBlock:

    def test_claude_model_uses_anthropic_base64_block(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        data_url = "data:image/jpeg;base64,QUJDRA=="

        block = svc._build_image_content_block("claude-3-7-sonnet", data_url)

        assert block["type"] == "image"
        assert block["source"]["type"] == "base64"
        assert block["source"]["media_type"] == "image/jpeg"
        assert block["source"]["data"] == "QUJDRA=="

    def test_non_claude_model_uses_image_url_block(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        data_url = "data:image/png;base64,AAA="

        block = svc._build_image_content_block("gpt-4o", data_url)

        assert block == {"type": "image_url", "image_url": {"url": data_url}}

    def test_claude_model_falls_back_when_not_data_url(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        not_data_url = "https://example.com/image.png"

        block = svc._build_image_content_block("claude-3-opus", not_data_url)

        assert block == {"type": "image_url", "image_url": {"url": not_data_url}}

    def test_return_signal_on_none_exhaustion(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 2)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        body = MagicMock(return_value=None)
        result = svc._run_with_retry(body, "gpt-4o", return_signal_on_error=True)
        assert result == APISignal.CONTENT_FILTER

    def test_custom_timeout_msg(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 1)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        body = MagicMock(return_value=None)
        with pytest.raises(RuntimeError, match="my custom msg"):
            svc._run_with_retry(body, "gpt-4o", timeout_msg="my custom msg")

    def test_content_filter_retries_then_exhausts(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.MAX_RETRIES", 3)
        monkeypatch.setattr("src.services.base_service.RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr("src.services.base_service.time.sleep", lambda _: None)
        monkeypatch.setattr("src.services.base_service.is_transient_error", lambda e: False)
        monkeypatch.setattr("src.services.base_service.classify_api_error",
                            lambda e, m: APISignal.CONTENT_FILTER)
        calls = []
        def body(attempt):
            calls.append(attempt)
            raise Exception("content_filter")
        with pytest.raises(Exception, match="content_filter"):
            svc._run_with_retry(body, "gpt-4o", return_signal_on_error=False)
        # Should have retried (content filter retries up to MAX_RETRIES-1)
        assert len(calls) >= 2


class TestImageMessages:

    def test_instructions_then_the_image_with_what_to_do(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        messages = svc._image_messages("gpt-4o", "developer", "SYS", "USR", "data:image/png;base64,AAA=")
        assert messages[0] == {"role": "developer", "content": "SYS"}
        assert messages[1]["role"] == "user"
        text, image = messages[1]["content"]
        assert text == {"type": "text", "text": "USR"}
        assert image == svc._build_image_content_block("gpt-4o", "data:image/png;base64,AAA=")


class TestImageForRequest:

    def test_a_blank_page_is_not_sent(self):
        processor = MagicMock()
        processor.is_blank_image.return_value = True
        assert BaseService._image_for_request(processor, "/scans/p1.png") is None
        processor.local_image_to_data_url.assert_not_called()

    def test_a_page_with_something_on_it_is_converted(self):
        processor = MagicMock()
        processor.is_blank_image.return_value = False
        processor.local_image_to_data_url.return_value = "data:image/png;base64,AAA="
        assert BaseService._image_for_request(processor, "/scans/p1.png") == "data:image/png;base64,AAA="

    def test_an_image_that_cannot_be_read_is_logged_and_raised(self, caplog):
        processor = MagicMock()
        processor.is_blank_image.return_value = False
        processor.local_image_to_data_url.side_effect = OSError("truncated")
        with caplog.at_level(logging.ERROR), pytest.raises(OSError):
            BaseService._image_for_request(processor, "/scans/p1.png")
        assert "p1.png" in caplog.text and "truncated" in caplog.text


class TestTextOrRetry:

    @staticmethod
    def _reply(content):
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = content
        return response

    def test_text_comes_back(self):
        assert BaseService._text_or_retry(self._reply("page text"), "OCR", 0) == "page text"

    @pytest.mark.parametrize("content", [None, "", "   \n", 42])
    def test_nothing_worth_keeping_asks_for_another_attempt(self, content):
        assert BaseService._text_or_retry(self._reply(content), "OCR", 0) is None

    def test_a_reply_with_no_choices_asks_for_another_attempt(self):
        response = MagicMock()
        response.choices = []
        assert BaseService._text_or_retry(response, "OCR", 0) is None

    def test_the_log_names_what_was_asked_and_which_attempt(self, caplog):
        with caplog.at_level(logging.WARNING):
            BaseService._text_or_retry(self._reply(""), "Refinement pass 2", 1)
        assert "Refinement pass 2 returned empty content (attempt 2/" in caplog.text


# ---------------------------------------------------------------------------
# _resolve_sampling_params — debug logging branch (line 76)
# ---------------------------------------------------------------------------

class TestResolveSamplingParams:

    def test_debug_logged_when_custom_temperature_set(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch, custom_temperature=0.3)
        with caplog.at_level(logging.DEBUG):
            svc._resolve_sampling_params("gpt-4o", 1.0, 1.0, 1000)
        assert any("Sampling params" in r.message for r in caplog.records)

    def test_debug_logged_when_custom_top_p_set(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch, custom_top_p=0.8)
        with caplog.at_level(logging.DEBUG):
            svc._resolve_sampling_params("gpt-4o", 1.0, 1.0, 1000)
        assert any("Sampling params" in r.message for r in caplog.records)

    def test_no_debug_when_no_custom_sampling_params(self, monkeypatch, caplog):
        svc = _make_svc(monkeypatch)
        with caplog.at_level(logging.DEBUG):
            svc._resolve_sampling_params("gpt-4o", 1.0, 1.0, 1000)
        assert not any("Sampling params" in r.message for r in caplog.records)

    def test_returns_custom_values_when_set(self, monkeypatch):
        svc = _make_svc(monkeypatch, custom_temperature=0.5, custom_top_p=0.7, custom_max_tokens=256)
        temp, top_p, max_tok = svc._resolve_sampling_params("gpt-4o", 1.0, 1.0, 1000)
        assert temp == 0.5
        assert top_p == 0.7
        assert max_tok == 256

    def test_falls_back_to_defaults_when_none(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        temp, top_p, max_tok = svc._resolve_sampling_params("gpt-4o", 0.9, 0.95, 500)
        assert temp == 0.9
        assert top_p == 0.95
        assert max_tok == 500  # _make_svc patches get_model_max_completion_tokens to return default


class TestMaxTokensFor:
    """_max_tokens_for(): -M wins over the setting, and either may be "max"."""

    @pytest.fixture()
    def limits(self, monkeypatch):
        known = {"gpt-4o": 16384}
        monkeypatch.setattr("src.services.base_service.get_model_max_output_tokens", known.get)
        monkeypatch.setattr(catalog_module, "get_model_max_output_tokens", known.get)
        monkeypatch.setattr(catalog_module, "get_model_max_completion_tokens", lambda m, d: d)

    def test_a_max_setting_asks_for_the_models_limit(self, monkeypatch, limits):
        svc = _make_svc(monkeypatch)
        assert svc._max_tokens_for("gpt-4o", ModelMaximum(4000)) == 16384

    def test_dash_m_max_asks_for_the_models_limit(self, monkeypatch, limits):
        svc = _make_svc(monkeypatch, custom_max_tokens=ModelMaximum())
        assert svc._max_tokens_for("gpt-4o", 4000) == 16384

    def test_dash_m_max_falls_back_to_the_services_number(self, monkeypatch, limits):
        svc = _make_svc(monkeypatch, custom_max_tokens=ModelMaximum())
        assert svc._max_tokens_for("gemini", 8000) == 8000

    def test_dash_m_max_falls_back_to_the_number_behind_a_max_setting(self, monkeypatch, limits):
        svc = _make_svc(monkeypatch, custom_max_tokens=ModelMaximum())
        assert svc._max_tokens_for("gemini", ModelMaximum(8000)) == 8000

    def test_a_number_given_with_dash_m_wins_over_a_max_setting(self, monkeypatch, limits):
        svc = _make_svc(monkeypatch, custom_max_tokens=500)
        assert svc._max_tokens_for("gpt-4o", ModelMaximum(4000)) == 500

    def test_an_unknown_limit_is_said_once(self, monkeypatch, limits, caplog):
        svc = _make_svc(monkeypatch)
        with caplog.at_level(logging.WARNING):
            svc._max_tokens_for("gemini", ModelMaximum(4000))
            svc._max_tokens_for("gemini", ModelMaximum(4000))
        said = [r for r in caplog.records if "test-model gemini" in r.getMessage()]
        assert len(said) == 1

    def test_a_known_limit_says_nothing(self, monkeypatch, limits, caplog):
        svc = _make_svc(monkeypatch)
        with caplog.at_level(logging.WARNING):
            svc._max_tokens_for("gpt-4o", ModelMaximum(4000))
        assert not caplog.records



# ---------------------------------------------------------------------------
# Learning which request fields a model refuses
# ---------------------------------------------------------------------------

# The error that prompted all of this: mistral-small-2503 routed through
# azure-ai, which rejects unknown keys in the request body outright. The web
# interface always asks for streamed usage totals, so every chat turn with
# that model failed — with a generic "something went wrong", because nothing
# recognised the error.
AZURE_AI_REFUSES_STREAM_OPTIONS = (
    "Error code: 422 - {'error': {'message': 'azure-ai error: "
    '{"detail":[{"type":"extra_forbidden","loc":["body","stream_options",'
    '"include_usage"],"msg":"Extra inputs are not permitted"}]}\', '
    "'code': 'Invalid input'}, 'provider': 'azure-ai'}"
)


class TestLearningRefusedFields:

    def _svc(self, monkeypatch, *, already_rejected=None):
        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        monkeypatch.setattr(
            "src.services.base_service.model_rejected_fields",
            lambda m: dict(already_rejected or {}),
        )
        return svc

    def test_refused_field_is_recorded_dropped_and_the_request_retried(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            "src.services.base_service.record_rejected_field",
            lambda model, field, reason: recorded.append((model, field)) or True,
        )
        svc = self._svc(monkeypatch)
        svc.client.chat.completions.create.side_effect = [
            Exception(AZURE_AI_REFUSES_STREAM_OPTIONS),
            "the reply",
        ]

        result = svc._create_completion_stream("mistral-small-2503", [{"role": "user", "content": "hi"}], 100)

        assert result == "the reply"
        assert recorded == [("mistral-small-2503", "stream_options")]
        # First attempt carried the field; the retry did not.
        first, second = svc.client.chat.completions.create.call_args_list
        assert "stream_options" in first.kwargs
        assert "stream_options" not in second.kwargs

    def test_a_field_already_known_to_be_refused_is_never_sent(self, monkeypatch):
        svc = self._svc(monkeypatch, already_rejected={"stream_options": "2026-07-29: nope"})
        svc.client.chat.completions.create.return_value = "the reply"

        svc._create_completion_stream("mistral-small-2503", [{"role": "user", "content": "hi"}], 100)

        kwargs = svc.client.chat.completions.create.call_args.kwargs
        assert "stream_options" not in kwargs
        assert svc.client.chat.completions.create.call_count == 1  # no failed first try

    def test_an_unrelated_error_is_raised_unchanged(self, monkeypatch):
        """A failure that isn't a field refusal must reach the caller untouched.

        Everything downstream — the retry loop, the model-access cleanup, the
        user-facing messages — depends on seeing the original error.
        """
        svc = self._svc(monkeypatch)
        svc.client.chat.completions.create.side_effect = Exception("rate_limit exceeded")
        with pytest.raises(Exception, match="rate_limit"):
            svc._create_completion("gpt-4o", [{"role": "user", "content": "hi"}], 100)
        assert svc.client.chat.completions.create.call_count == 1

    def test_a_field_the_request_never_sent_is_not_recorded(self, monkeypatch):
        """Guards against a pattern reading the wrong word out of a new error.

        Recording a field that wasn't in the request would put nonsense in the
        catalog for good, and dropping it would change nothing — so the real
        failure would look handled while still happening.
        """
        recorded = []
        monkeypatch.setattr(
            "src.services.base_service.record_rejected_field",
            lambda model, field, reason: recorded.append(field) or True,
        )
        svc = self._svc(monkeypatch)
        svc.client.chat.completions.create.side_effect = Exception(
            "Error code: 400 - Unrecognized request argument supplied: nonesuch"
        )
        with pytest.raises(Exception, match="nonesuch"):
            svc._create_completion("gpt-4o", [{"role": "user", "content": "hi"}], 100)
        assert recorded == []

    @pytest.mark.parametrize("field", ["model", "messages", "stream"])
    def test_the_request_essentials_are_never_dropped(self, monkeypatch, field):
        """However a provider phrases it, a request still needs these.

        Both halves are checked: a catalog that already names one of them, and
        an error asking for one to be dropped.
        """
        svc = self._svc(monkeypatch, already_rejected={field: "somehow recorded"})
        svc.client.chat.completions.create.return_value = "the reply"
        svc._create_completion_stream("m", [{"role": "user", "content": "hi"}], 100)
        assert field in svc.client.chat.completions.create.call_args.kwargs

        svc2 = self._svc(monkeypatch)
        svc2.client.chat.completions.create.side_effect = Exception(
            f"Error code: 400 - {{'error': {{'message': 'Unknown parameter.', 'param': '{field}'}}}}"
        )
        with pytest.raises(Exception, match="Unknown parameter"):
            svc2._create_completion("m", [{"role": "user", "content": "hi"}], 100)

    def test_two_refused_fields_are_learned_one_after_the_other(self, monkeypatch):
        """Providers report one objection at a time, so one turn may need two passes."""
        monkeypatch.setattr("src.services.base_service.record_rejected_field", lambda *a: True)
        svc = self._svc(monkeypatch)
        svc.client.chat.completions.create.side_effect = [
            Exception(AZURE_AI_REFUSES_STREAM_OPTIONS),
            Exception("Error code: 400 - {'error': {'param': 'presence_penalty'}, "
                      "'message': 'unsupported parameter'}"),
            "the reply",
        ]
        result = svc._create_completion_stream(
            "m", [{"role": "user", "content": "hi"}], 100, presence_penalty=0.3,
        )
        assert result == "the reply"
        final = svc.client.chat.completions.create.call_args.kwargs
        assert "stream_options" not in final and "presence_penalty" not in final

    def test_a_provider_that_objects_endlessly_does_not_loop_forever(self, monkeypatch):
        monkeypatch.setattr("src.services.base_service.record_rejected_field", lambda *a: True)
        svc = self._svc(monkeypatch)
        svc.client.chat.completions.create.side_effect = Exception(AZURE_AI_REFUSES_STREAM_OPTIONS)
        with pytest.raises(Exception, match="Extra inputs"):
            svc._create_completion_stream("m", [{"role": "user", "content": "hi"}], 100)
        assert svc.client.chat.completions.create.call_count <= 4


class TestARequestEventuallyGivesUp:
    """Without a time limit, a provider that goes quiet hangs the work forever.

    There is no retry to rescue that and no error to report: a translation
    simply never finishes, and in the browser it is a job whose progress bar
    never moves again. Alternate endpoints already had a limit; the gateway
    every professor actually uses did not.
    """

    def _built(self, monkeypatch):
        """The keyword arguments the gateway client was constructed with."""
        import src.services.base_service as bs
        seen = {}

        class FakePortkey:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        monkeypatch.setattr(bs, "Portkey", FakePortkey)
        bs._client_with_a_time_limit("test-key")
        return seen

    def test_the_gateway_is_asked_to_give_up(self, monkeypatch):
        from src.settings import REQUEST_TIMEOUT_SECONDS
        built = self._built(monkeypatch)
        assert built["request_timeout"] == int(REQUEST_TIMEOUT_SECONDS * 1000)

    def test_the_gateway_limit_is_sent_in_milliseconds(self, monkeypatch):
        """Seconds here means giving up after a few thousandths of one.

        Every other duration in this codebase is seconds, so this is the one
        place the unit differs — and getting it wrong 408s nearly every
        request, which has already happened once.
        """
        from src.settings import REQUEST_TIMEOUT_SECONDS
        built = self._built(monkeypatch)
        assert built["request_timeout"] > REQUEST_TIMEOUT_SECONDS

    def test_there_is_a_limit_enforced_on_this_computer_too(self, monkeypatch):
        """The gateway's own limit is no use if the gateway is what went quiet."""
        built = self._built(monkeypatch)
        assert "http_client" in built
        assert built["http_client"].timeout.read is not None

    def test_failing_to_connect_is_known_quickly(self, monkeypatch):
        """No reason to sit on 'this computer cannot reach the gateway'."""
        built = self._built(monkeypatch)
        timeout = built["http_client"].timeout
        assert timeout.connect < timeout.read

    def test_waiting_for_a_long_page_is_not_cut_off(self, monkeypatch):
        """A dense page can genuinely take minutes; a short limit breaks work."""
        built = self._built(monkeypatch)
        assert built["http_client"].timeout.read >= 120

    def test_the_keyword_is_one_the_client_actually_takes(self):
        """Portkey accepts any keyword in silence, so a wrong name does nothing.

        `timeout=` is the obvious guess and is simply ignored — no error, no
        limit, and nothing to notice until something hangs. This checks the
        name against the real constructor rather than against a fake.
        """
        import inspect

        from portkey_ai import Portkey
        accepted = inspect.signature(Portkey.__init__).parameters
        assert "request_timeout" in accepted
        assert "timeout" not in accepted, "if this ever appears, prefer it and say so"

    def test_every_service_gets_one(self, monkeypatch):
        """Built in one place so no service can be constructed without it."""
        import src.services.base_service as bs
        seen = {}

        class FakePortkey:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        monkeypatch.setattr(bs, "Portkey", FakePortkey)
        bs.BaseService(api_key="test-key", professor="jh43")
        assert "request_timeout" in seen and "http_client" in seen


class TestAnUnpricedCallReachesTheReport:
    """End to end with a real tracker, not a stand-in.

    The unit tests above check the call is made. This checks it arrives
    somewhere a professor will see it — which is the whole point of counting.
    """

    @pytest.fixture
    def svc_with_a_real_tracker(self, monkeypatch, tmp_path):
        import src.tracking.token_tracker as tt

        monkeypatch.setattr(tt, "data_root", lambda: tmp_path)
        svc = _make_svc(monkeypatch)
        svc.token_tracker = tt.TokenTracker(professor="demo", monthly_limit=250.0)
        return svc

    def test_it_shows_in_the_month_s_budget_status(self, svc_with_a_real_tracker):
        svc = svc_with_a_real_tracker
        for _ in range(3):
            svc._record_response_usage(_Response(with_usage=False), "gpt-4o")

        status = svc.token_tracker.get_monthly_budget_status()
        assert status["unreported_calls"] == 3
        # Counting one must not invent a cost for it — what it cost is exactly
        # what is not known.
        assert status["monthly_usage"]["total_cost"] == 0

    def test_the_report_says_what_it_could_not_count(self, svc_with_a_real_tracker, capsys):
        svc = svc_with_a_real_tracker
        svc._record_response_usage(_Response(with_usage=False), "gpt-4o")

        svc.token_tracker.print_usage_report()
        out = capsys.readouterr().out
        assert "Uncounted Spending" in out
        assert "1 call this month was not priced" in out
        assert "usage adjust" in out


class TestTheCatalogIsAskedAboutTheRightModel:
    """A model on an endpoint is known by two names, and only one is the catalog's.

    What the request sends is the name the endpoint knows (``qwen3.8:27b-mlx``);
    what the catalog records against it is filed under the name ``-m`` takes,
    endpoint and colon included (``my_mac_studio:qwen3.8:27b-mlx``). Asking the
    catalog the first name finds nothing, and finding nothing reads as an answer
    of "no" — which is how a model that can read images came to be refused one.
    """

    @staticmethod
    def _on_an_endpoint(monkeypatch, **kwargs) -> BaseService:
        from src.services.api_config import APIConfig

        svc = _make_svc(monkeypatch, **kwargs)
        svc._endpoint = APIConfig(
            api_name="my_mac_studio",
            display_name="My Mac Studio",
            base_url="http://localhost:11434/v1",
            api_key="",
            default_model="qwen3.8:27b-mlx",
        )
        svc.endpoint_name = "my_mac_studio"
        return svc

    def test_an_endpoint_s_model_is_asked_for_under_the_catalog_s_name(self, monkeypatch):
        svc = self._on_an_endpoint(monkeypatch)
        assert svc._catalog_model_name("qwen3.8:27b-mlx") == "my_mac_studio:qwen3.8:27b-mlx"

    def test_a_sandbox_model_keeps_the_only_name_it_has(self, monkeypatch):
        svc = _make_svc(monkeypatch)
        assert svc._catalog_model_name("gpt-4o") == "gpt-4o"

    def test_the_response_length_cap_is_looked_up_under_that_name(self, monkeypatch):
        svc = self._on_an_endpoint(monkeypatch)
        asked: list[str] = []
        monkeypatch.setattr(
            "src.services.base_service.get_model_max_completion_tokens",
            lambda m, d: asked.append(m) or d,
        )
        svc._resolve_sampling_params("qwen3.8:27b-mlx", 0.3, 0.95, 4096)
        assert asked == ["my_mac_studio:qwen3.8:27b-mlx"]

    def test_what_the_model_refuses_is_looked_up_under_that_name(self, monkeypatch):
        svc = self._on_an_endpoint(monkeypatch)
        asked: list[str] = []
        monkeypatch.setattr(
            "src.services.base_service.model_rejected_fields",
            lambda m: asked.append(m) or {},
        )
        monkeypatch.setattr(
            "src.services.base_service.model_max_tokens_field", lambda m: "max_tokens"
        )
        kwargs = svc._build_completion_kwargs(
            model="qwen3.8:27b-mlx", messages=[], max_tokens=100,
            temperature=None, top_p=None, stream=False, extra_kwargs={},
        )
        assert asked == ["my_mac_studio:qwen3.8:27b-mlx"]
        # The request itself still sends the name the endpoint knows.
        assert kwargs["model"] == "qwen3.8:27b-mlx"

    def test_a_refusal_is_recorded_under_that_name(self, monkeypatch):
        """Otherwise nothing is recorded at all, and the same refusal repeats forever."""
        recorded: list[str] = []
        monkeypatch.setattr(
            "src.services.base_service.record_rejected_field",
            lambda m, field, reason: recorded.append(m) or True,
        )
        svc = self._on_an_endpoint(monkeypatch)

        attempts = {"n": 0}

        def refuse_then_accept(**kwargs):
            attempts["n"] += 1
            if "stream_options" in kwargs:
                raise ValueError("Unrecognized request argument supplied: stream_options")
            return "answered"

        svc.client.chat.completions.create = refuse_then_accept
        result = svc._send_completion(
            {"model": "qwen3.8:27b-mlx", "messages": [], "stream_options": {}},
            "qwen3.8:27b-mlx",
        )
        assert result == "answered"
        assert recorded == ["my_mac_studio:qwen3.8:27b-mlx"]


class TestTheCapIsKeptWithinWhatTheModelCanGive:
    """-M above a model's tested limit is lowered, not sent to be refused."""

    @staticmethod
    def _svc(monkeypatch) -> BaseService:
        from src.models.catalog import within_output_limit

        svc = _make_svc(monkeypatch)
        monkeypatch.setattr("src.services.base_service.within_output_limit", within_output_limit)
        monkeypatch.setattr("src.services.base_service.model_max_tokens_field", lambda m: "max_tokens")
        monkeypatch.setattr(catalog_module, "load_model_catalog", lambda: {"models": {
            "gpt-4o": {"max_output_tokens": 16384},
            "untested": {},
        }})
        return svc

    @staticmethod
    def _cap(svc, model, max_tokens):
        return svc._build_completion_kwargs(
            model=model, messages=[], max_tokens=max_tokens,
            temperature=None, top_p=None, stream=False, extra_kwargs={},
        )["max_tokens"]

    def test_a_cap_above_the_limit_is_lowered_to_it(self, monkeypatch):
        assert self._cap(self._svc(monkeypatch), "gpt-4o", 200_000) == 16384

    def test_a_cap_within_the_limit_is_left_alone(self, monkeypatch):
        assert self._cap(self._svc(monkeypatch), "gpt-4o", 4000) == 4000

    def test_a_model_whose_limit_is_unknown_gets_what_was_asked(self, monkeypatch):
        assert self._cap(self._svc(monkeypatch), "untested", 200_000) == 200_000

    def test_the_person_is_told_once_not_once_per_page(self, monkeypatch, caplog):
        svc = self._svc(monkeypatch)
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                self._cap(svc, "gpt-4o", 200_000)
        said = [r.getMessage() for r in caplog.records if "at most" in r.getMessage()]
        assert said == [
            "gpt-4o can write at most 16,384 tokens in one answer, so that is what "
            "was asked for instead of 200,000."
        ]
