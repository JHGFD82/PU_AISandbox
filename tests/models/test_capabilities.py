"""Tests for finding out what a model can do by asking it.

The behaviour these protect is mostly about restraint. Testing a model is easy;
what is hard is not recording an answer when the test didn't actually produce
one. A model that failed to answer because the network dropped must not come
out of this marked unable to read images — that is the fault the whole module
exists to remove, and it would be reintroduced silently.
"""

import httpx
import pytest

from src.models.capabilities import (
    CapabilityReport,
    apply_capability_report,
    probe_model_capabilities,
    stated_output_limit,
)


class FakeModel:
    """Stands in for a provider, refusing whatever it is told to refuse.

    Args:
        refuses: Field names this model rejects, as a provider would phrase it.
        wants_max_completion_tokens: Whether it insists on the other name for
                                     the response-length setting.
        system_role: The label it accepts on an opening instruction.
        sees_images: Whether it accepts a request carrying a picture.
        output_limit: The longest answer it will give. A request for more is
                      refused in OpenAI's words; ``None`` takes any cap
                      without a word, as Gemini and Mistral do.
    """

    def __init__(self, refuses=(), wants_max_completion_tokens=False,
                 system_role="system", sees_images=True, output_limit=16384):
        self.chat = self
        self.completions = self
        self.requests = []
        self._refuses = set(refuses)
        self._wants_mct = wants_max_completion_tokens
        self._system_role = system_role
        self._sees_images = sees_images
        self._output_limit = output_limit

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if self._wants_mct and "max_tokens" in kwargs:
            raise Exception(
                "Unsupported parameter: 'max_tokens' is not supported with this "
                "model. Use 'max_completion_tokens' instead."
            )
        if not self._wants_mct and "max_completion_tokens" in kwargs:
            raise Exception("Unrecognized request argument supplied: max_completion_tokens")
        for message in kwargs.get("messages", []):
            role = message.get("role")
            if role in ("system", "developer") and role != self._system_role:
                raise Exception(
                    f"Unsupported value: 'messages[0].role' does not support '{role}' "
                    "with this model."
                )
            content = message.get("content")
            if isinstance(content, list) and not self._sees_images:
                raise Exception("Invalid content type. image_url is only supported by certain models.")
        for name in self._refuses:
            if name in kwargs:
                raise Exception(f"Unsupported value: '{name}' is not supported with this model.")
        cap = kwargs.get("max_tokens", kwargs.get("max_completion_tokens"))
        if self._output_limit is not None and cap > self._output_limit:
            raise Exception(
                f"Error code: 400 - max_tokens is too large: {cap}. This model supports "
                f"at most {self._output_limit} completion tokens, whereas you provided {cap}."
            )
        return {"choices": []}


class AlwaysFails:
    """A provider that never answers, for whatever reason it is given."""

    def __init__(self, error):
        self.chat = self
        self.completions = self
        self.error = error
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        raise self.error


class TestAnOrdinaryModel:
    def test_it_is_recorded_as_able_to_read_images(self):
        report = probe_model_capabilities("plain-model", FakeModel())
        assert report.findings["supports_vision"] is True

    def test_nothing_odd_is_recorded_against_it(self):
        """A model with no quirks should add no quirks to the catalog."""
        report = probe_model_capabilities("plain-model", FakeModel())
        assert "rejects" not in report.findings
        assert "prefers" not in report.findings

    def test_every_question_gets_an_answer(self):
        report = probe_model_capabilities("plain-model", FakeModel())
        assert report.unsettled == []
        assert report.reachable is True


class TestAModelThatCannotSee:
    def test_it_is_recorded_as_text_only(self):
        report = probe_model_capabilities("text-only", FakeModel(sees_images=False))
        assert report.findings["supports_vision"] is False

    def test_the_refusal_does_not_stop_the_other_answers(self):
        report = probe_model_capabilities("text-only", FakeModel(sees_images=False))
        assert report.reachable is True
        assert any("Cannot read images" in line for line in report.settled)


class TestAReasoningModel:
    """The awkward case: a different name, a different role, no sampling."""

    @pytest.fixture
    def report(self):
        return probe_model_capabilities("reasoning-model", FakeModel(
            refuses=("temperature", "top_p"),
            wants_max_completion_tokens=True,
            system_role="developer",
        ))

    def test_it_learns_the_other_name_for_the_length_setting(self, report):
        assert report.findings["prefers"]["max_tokens_field"] == "max_completion_tokens"

    def test_it_learns_the_other_label_for_the_opening_instruction(self, report):
        assert report.findings["prefers"]["system_role"] == "developer"

    def test_it_learns_both_sampling_settings_separately(self, report):
        assert set(report.findings["rejects"]) == {"temperature", "top_p"}

    def test_it_still_settles_whether_the_model_can_see(self, report):
        """The earlier quirks must not derail the question that follows them."""
        assert report.findings["supports_vision"] is True

    def test_later_probes_use_the_name_the_model_asked_for(self):
        """Once corrected, every following request has to carry the right name.

        Otherwise each later probe fails for a reason that has nothing to do
        with what it was testing, and its answer is recorded wrongly.
        """
        model = FakeModel(wants_max_completion_tokens=True)
        probe_model_capabilities("reasoning-model", model)
        after_correction = model.requests[1:]
        assert after_correction
        assert all("max_completion_tokens" in r for r in after_correction)


class TestAModelThatRefusesOnlyOneSamplingSetting:
    def test_the_other_one_is_not_recorded_as_refused(self):
        """Testing them together would blame both for one refusal."""
        report = probe_model_capabilities("picky", FakeModel(refuses=("temperature",)))
        assert set(report.findings.get("rejects", {})) == {"temperature"}


class TestWhenTheTestCannotBeRun:
    """The restraint that matters. None of these may record an answer."""

    def test_a_network_failure_records_nothing(self):
        client = AlwaysFails(httpx.ConnectError("connection refused"))
        report = probe_model_capabilities("unreachable", client)
        assert report.reachable is False
        assert report.findings == {}

    def test_a_timeout_does_not_mark_a_model_text_only(self):
        """The exact fault this module replaces: a capable model marked blind."""
        client = AlwaysFails(httpx.ReadTimeout("timed out"))
        report = probe_model_capabilities("slow", client)
        assert "supports_vision" not in report.findings

    def test_it_gives_up_rather_than_paying_for_every_probe(self):
        """One failed request is enough to know the rest will fail too."""
        client = AlwaysFails(httpx.ConnectError("connection refused"))
        probe_model_capabilities("unreachable", client)
        assert client.calls == 1

    def test_it_says_why_nothing_was_settled(self):
        client = AlwaysFails(httpx.ConnectError("connection refused"))
        report = probe_model_capabilities("unreachable", client)
        assert report.unsettled


class TestFoldingTheAnswersIntoThecatalog:
    def test_a_quirk_learned_from_a_real_refusal_is_not_dropped(self):
        """Testing doesn't hit every field, so it must not replace the list.

        stream_options is learned in production from a provider's refusal and
        is not among the things tested here. Replacing rejects wholesale would
        lose it and bring back the failure that taught it.
        """
        entry = {"input": 1.0, "rejects": {"stream_options": "learned in production"}}
        report = CapabilityReport(findings={"rejects": {"temperature": "tested on add"}})
        merged = apply_capability_report(entry, report)
        assert merged["rejects"] == {
            "stream_options": "learned in production",
            "temperature": "tested on add",
        }

    def test_pricing_and_other_fields_survive(self):
        entry = {"input": 2.5, "output": 10.0, "portkey_id": "openai/gpt-4o"}
        report = CapabilityReport(findings={"supports_vision": True})
        merged = apply_capability_report(entry, report)
        assert merged["input"] == 2.5
        assert merged["portkey_id"] == "openai/gpt-4o"

    def test_an_unreachable_model_changes_nothing(self):
        entry = {"input": 1.0, "supports_vision": True}
        report = CapabilityReport(findings={"supports_vision": False}, reachable=False)
        assert apply_capability_report(entry, report) == entry

    def test_the_original_entry_is_left_alone(self):
        """A caller that decides not to save must not have changed anything."""
        entry = {"input": 1.0}
        apply_capability_report(entry, CapabilityReport(findings={"supports_vision": True}))
        assert entry == {"input": 1.0}


class TestTheCostOfTesting:
    def test_a_probe_asks_for_barely_any_output(self):
        """These requests are billed to a professor's key.

        A ceiling rather than an exact figure: this asserted exactly one token,
        which is what a reasoning model refuses outright — the assertion was
        holding the bug in place. What matters is that it stays negligible.

        The one exception is the request that asks for far too much on purpose,
        so the refusal says what the most is; it asks for a one-word answer.
        """
        model = FakeModel()
        probe_model_capabilities("plain-model", model)
        *ordinary, asks_for_too_much = model.requests
        for request in ordinary:
            length = request.get("max_tokens", request.get("max_completion_tokens"))
            assert 0 < length <= 32
        assert asks_for_too_much["max_tokens"] > 1_000_000
        assert "single word" in asks_for_too_much["messages"][0]["content"]

    def test_an_ordinary_model_is_settled_in_a_handful_of_requests(self):
        model = FakeModel()
        probe_model_capabilities("plain-model", model)
        assert len(model.requests) <= 6

    @pytest.mark.parametrize("message", [
        "Error code: 401 - Invalid API key provided",
        "Error code: 429 - Rate limit reached for this model",
        "Error code: 403 - You do not have permission to use this model",
        "Connection error while reaching the provider",
        "Error code: 503 - Service Unavailable",
    ])
    def test_a_failure_that_is_not_the_model_settles_nothing(self, message):
        """None of these are the model saying what it can do.

        An invalid key mentions the word 'invalid'; a rate limit is a refusal
        of a sort. Reading either as the model turning down a request field is
        how a working model ends up recorded as broken.
        """
        report = probe_model_capabilities("innocent", AlwaysFails(Exception(message)))
        assert report.findings == {}
        assert report.reachable is False


class TestTheRefusalTestItself:
    """The single distinction the whole module rests on."""

    @pytest.mark.parametrize("message", [
        "Unsupported parameter: 'max_tokens' is not supported with this model.",
        "Invalid content type. image_url is only supported by certain models.",
        "Extra inputs are not permitted",
        "Unrecognized request argument supplied: stream_options",
    ])
    def test_a_provider_turning_down_a_field_counts(self, message):
        from src.models.capabilities import _is_a_refusal
        assert _is_a_refusal(Exception(message)) is True

    @pytest.mark.parametrize("message", [
        "Invalid API key provided: sk-abc",
        "Request timed out after 30s",
        "Connection refused",
        "Error code: 500 - internal server error",
        "Error code: 429 - too many requests",
    ])
    def test_everything_else_does_not(self, message):
        from src.models.capabilities import _is_a_refusal
        assert _is_a_refusal(Exception(message)) is False


class TestRecordingThatATestHappened:
    """Telling "found to be text-only" apart from "nobody ever asked".

    Every other field looks identical in those two cases. Without this the
    settings page cannot offer to test the second, because it cannot see it.
    """

    def test_a_completed_test_is_dated(self):
        report = CapabilityReport(findings={"supports_vision": False})
        assert apply_capability_report({}, report)["last_tested"]

    def test_a_model_that_could_not_be_reached_is_not(self):
        report = CapabilityReport(reachable=False)
        assert "last_tested" not in apply_capability_report({}, report)

    def test_a_tested_model_with_no_quirks_at_all_still_counts_as_tested(self):
        """Nothing found is a result, not an absence of one."""
        merged = apply_capability_report({}, CapabilityReport(
            findings={"supports_vision": True}, settled=["Can read images"]))
        assert merged["last_tested"]


class TestTheSweepOf2026_08_03:
    """The three faults a real sweep of 28 models exposed, all at once.

    Every one of them wrote a confident wrong answer rather than declining to
    answer — the failure mode this module was built to prevent, arriving by
    routes the first version didn't consider.
    """

    def test_a_refusal_about_something_else_does_not_settle_vision(self):
        """gpt-5, gpt-5.1, gpt-5.2, gpt-5.4 and o3-mini were marked text-only.

        None of them had refused an image. They had refused the *name of the
        response-length setting*, and the vision probe recorded "cannot read
        images" from that — an answer to a question nobody asked. So the
        refusal here says nothing about pictures.
        """
        class RefusesTheImageRequestForAnotherReason:
            def __init__(self):
                self.chat = self
                self.completions = self

            def create(self, **kwargs):
                carries_a_picture = any(
                    isinstance(m.get("content"), list) for m in kwargs.get("messages", [])
                )
                if carries_a_picture:
                    raise Exception(
                        "Unsupported parameter: 'max_tokens' is not supported with "
                        "this model."
                    )
                return {"choices": []}

        report = probe_model_capabilities("misleading", RefusesTheImageRequestForAnotherReason())
        assert "supports_vision" not in report.findings
        assert any("something else" in line for line in report.unsettled)

    def test_a_refusal_that_is_about_the_picture_still_settles_it(self):
        """The fix must not make the question unanswerable."""
        report = probe_model_capabilities("text-only", FakeModel(sees_images=False))
        assert report.findings["supports_vision"] is False

    def test_a_cap_of_one_token_is_not_read_as_a_refusal(self):
        """A reasoning model spends its allowance before it can reply.

        'Could not finish the message because max_tokens was reached' is the
        cap being too low, not the field being wrong. Read as a refusal, it
        made the probe give up on the request shape and mark the model as
        refusing everything after it.
        """
        from src.models.capabilities import _is_a_refusal
        assert _is_a_refusal(Exception(
            "Error code: 400 - {'error': {'message': 'Could not finish the message "
            "because max_tokens or model output limit was reached.', 'type': "
            "'invalid_request_error'}}"
        )) is False

    def test_the_error_envelope_alone_is_not_a_refusal(self):
        """'invalid_request_error' is the type on every 4xx body, 404 included.

        Matching it made a missing model look like one refusing every field.
        """
        from src.models.capabilities import _is_a_refusal
        assert _is_a_refusal(Exception(
            "Error code: 404 - {'error': {'message': 'The model `gpt-35-turbo-16k` "
            "does not exist or you do not have access to it.', 'type': "
            "'invalid_request_error', 'code': 'model_not_found'}}"
        )) is False

    def test_a_model_that_does_not_exist_is_said_to_be_missing(self):
        """gpt-35-turbo, gpt-35-turbo-16k and gpt-4-32k are all gone.

        All three were recorded as tested and text-only, with a date, because
        every probe failed identically and that read as a model refusing
        everything.
        """
        client = AlwaysFails(Exception(
            "Error code: 404 - The model `gpt-4-32k` does not exist or you do not "
            "have access to it."
        ))
        report = probe_model_capabilities("gpt-4-32k", client)
        assert report.missing is True
        assert report.reachable is False
        assert report.findings == {}
        assert report.settled == []

    def test_a_missing_model_costs_one_request_not_five(self):
        client = AlwaysFails(Exception("Error code: 404 - model_not_found"))
        probe_model_capabilities("gone", client)
        assert client.calls == 1

    def test_nothing_is_written_for_a_missing_model(self):
        """Its existing entry must survive untouched, ready to be removed."""
        entry = {"input": 1.0, "supports_vision": True}
        report = CapabilityReport(reachable=False, missing=True)
        assert apply_capability_report(entry, report) == entry

    def test_an_unsettled_request_shape_stops_the_rest(self):
        """Probes after an unaddressable request collect meaningless refusals.

        They were being kept as answers. One request to find out, then stop.
        """
        class RefusesBothNames:
            def __init__(self):
                self.chat = self
                self.completions = self
                self.calls = 0
            def create(self, **kwargs):
                self.calls += 1
                raise Exception("Unsupported parameter: max_tokens is not supported. "
                                "Use 'max_completion_tokens' instead.")

        client = RefusesBothNames()
        report = probe_model_capabilities("impossible", client)
        assert client.calls == 2
        assert "supports_vision" not in report.findings

    def test_the_cap_leaves_room_for_a_reasoning_model_to_answer(self):
        model = FakeModel()
        probe_model_capabilities("plain-model", model)
        caps = [r.get("max_tokens", r.get("max_completion_tokens")) for r in model.requests]
        assert all(c >= 16 for c in caps), caps

    @pytest.mark.parametrize("message,label", [
        ("azure-ai error: `temperature` is deprecated for this model.", "refusal"),
        ("azure-ai error: `top_p` is deprecated for this model.", "refusal"),
    ])
    def test_a_dropped_sampling_setting_is_a_refusal(self, message, label):
        """The Claude models say it this way, and it is the answer being sought.

        Trimming the refusal phrases to stop a 404 matching also stopped this
        matching, so testing gave up at the temperature probe and never reached
        the question about images.
        """
        from src.models.capabilities import _is_a_refusal
        assert _is_a_refusal(Exception(message)) is True

    @pytest.mark.parametrize("message", [
        "google error: This model models/gemini-3-pro-preview is no longer available.",
        "The model `gpt-4-32k` does not exist or you do not have access to it.",
        "invalid target name found in the query router",
    ])
    def test_every_way_a_provider_says_the_model_is_gone(self, message):
        """Three providers, three wordings, one meaning."""
        from src.models.capabilities import model_is_missing
        assert model_is_missing(Exception(message)) is True

    def test_a_model_that_drops_sampling_is_still_asked_about_images(self):
        """The whole point: one refusal must not end the questioning."""
        model = FakeModel(refuses=("temperature", "top_p"))
        report = probe_model_capabilities("claude-like", model)
        assert report.findings["supports_vision"] is True
        assert set(report.findings["rejects"]) == {"temperature", "top_p"}


class TestOneSlowModelCannotHoldUpTheRest:
    """A sweep stalled for seven minutes on a single unanswered request.

    It would have waited indefinitely; in the browser that is a page that never
    comes back. The client the tests go through now gives up.
    """

    def test_the_testing_client_gives_up_on_its_own(self):
        """The client-side half, which is the one that saves us.

        Written after a first attempt passed `timeout=` — a keyword Portkey's
        constructor does not take. It was swallowed silently and did nothing,
        so the "fix" changed no behaviour at all.
        """
        from src.models.capabilities import client_for_testing

        client = client_for_testing("sk-test")
        transport_timeout = getattr(getattr(client, "_client", None), "timeout", None)
        assert transport_timeout is not None, "a probe could wait forever"
        assert transport_timeout.read and transport_timeout.read <= 120

    def test_it_also_asks_the_gateway_to_give_up(self):
        """The other half: it stops a request the gateway is still holding."""
        from src.models.capabilities import client_for_testing

        assert getattr(client_for_testing("sk-test"), "request_timeout", None)

    def test_the_gateway_timeout_is_sent_in_milliseconds(self):
        """It is milliseconds here and seconds everywhere else in this codebase.

        Sent as seconds, it asks the gateway to give up after sixty thousandths
        of a second, and nearly every request fails with a 408. That is not a
        timeout doing its job — it is a sweep that cannot test anything.
        """
        from src.models.capabilities import (
            _TESTING_TIMEOUT_SECONDS,
            client_for_testing,
        )

        client = client_for_testing("sk-test")
        assert client.request_timeout == int(_TESTING_TIMEOUT_SECONDS * 1000)
        # A plain sanity floor: any real request needs more than a second.
        assert client.request_timeout >= 1000

    def test_every_route_builds_it_the_same_way(self):
        """Three callers each built their own, and one forgetting is enough.

        testing_target() counts: it hands back client_for_testing()'s client for
        a sandbox model, and the endpoint's own for a model on one.
        """
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        sources = [
            root / "src" / "models" / "pricing.py",
            root / "src" / "runtime" / "info_commands.py",
            root / "plugins" / "webui" / "src" / "app.py",
        ]
        for path in sources:
            body = path.read_text()
            if "probe_model_capabilities" not in body:
                continue
            assert "client_for_testing" in body or "testing_target" in body, (
                f"{path.name} builds its own client"
            )
            assert "Portkey(api_key" not in body, f"{path.name} still builds a raw client"


class TestTheLongestAnswerAModelCanGive:
    """The limit is read out of the provider's refusal of a far larger cap.

    The wordings below are copied from real refusals seen on 30 Oct 2026.
    """

    def test_it_is_read_from_the_refusal(self):
        report = probe_model_capabilities("plain-model", FakeModel(output_limit=16384))
        assert report.findings["max_output_tokens"] == 16384
        assert "Longest answer it can give: 16,384 tokens" in report.settled

    def test_it_is_asked_for_by_the_name_the_model_wants(self):
        model = FakeModel(wants_max_completion_tokens=True, output_limit=128000)
        report = probe_model_capabilities("reasoner", model)
        assert report.findings["max_output_tokens"] == 128000
        assert "max_completion_tokens" in model.requests[-1]

    def test_a_provider_that_does_not_check_settles_nothing(self):
        """Gemini and Mistral take ten million and answer; that says nothing."""
        report = probe_model_capabilities("lenient", FakeModel(output_limit=None))
        assert "max_output_tokens" not in report.findings
        assert any("longest answer" in line for line in report.unsettled)
        assert report.findings["supports_vision"] is True

    def test_it_lands_in_the_catalog_entry(self):
        report = probe_model_capabilities("plain-model", FakeModel(output_limit=16384))
        assert apply_capability_report({"input": 1.0}, report)["max_output_tokens"] == 16384

    @pytest.mark.parametrize("message, limit", [
        ("Error code: 400 - {'error': {'message': 'max_tokens is too large: 10000000. "
         "This model supports at most 16384 completion tokens, whereas you provided "
         "10000000.', 'type': 'invalid_request_error', 'param': 'max_tokens', "
         "'code': 'invalid_value'}}", 16384),
        ("Error code: 400 - {'error': {'message': 'azure-ai error: max_tokens: 10000000 "
         "> 128000, which is the maximum allowed number of output tokens for "
         "claude-opus-4-8', 'type': 'invalid_request_error'}}", 128000),
    ])
    def test_each_providers_wording_is_read(self, message, limit):
        assert stated_output_limit(message) == limit

    def test_the_most_a_model_can_read_and_write_together_is_not_taken(self):
        """Llama on Azure names its whole context, not the longest answer.

        Recording 131,072 as the longest answer would let a request ask for
        far more than the model will write.
        """
        message = (
            "Error code: 400 - azure-ai error: Model does not support request parameter "
            "value supplied: Request context length (10,000,025 tokens) exceeds the "
            "maximum sequence length for this model (131,072 tokens). Estimated prompt "
            "tokens: 25, max_tokens: 10,000,000."
        )
        assert stated_output_limit(message) is None

        class NamesItsContextInstead(FakeModel):
            def create(self, **kwargs):
                if kwargs.get("max_tokens", 0) > 1_000_000:
                    raise Exception(message)
                return super().create(**kwargs)

        report = probe_model_capabilities("llama", NamesItsContextInstead())
        assert "max_output_tokens" not in report.findings
        assert report.findings["supports_vision"] is True

    def test_a_limit_containing_a_status_code_is_still_a_refusal(self):
        """14010 contains "401", which elsewhere means a refused key."""
        report = probe_model_capabilities("odd-limit", FakeModel(output_limit=14010))
        assert report.findings["max_output_tokens"] == 14010
        assert report.reachable is True

    def test_a_temporary_failure_here_keeps_the_earlier_answers(self):
        class DropsTheLastRequest(FakeModel):
            def create(self, **kwargs):
                if kwargs.get("max_tokens", 0) > 1_000_000:
                    raise Exception("Connection error while reaching the provider")
                return super().create(**kwargs)

        report = probe_model_capabilities("flaky", DropsTheLastRequest())
        assert report.findings["supports_vision"] is True
        assert "max_output_tokens" not in report.findings
        assert report.reachable is True

    @pytest.mark.parametrize("message", [
        "supports at most 10000000 completion tokens",
        "supports at most 0 completion tokens",
    ])
    def test_a_figure_that_cannot_be_the_reason_is_ignored(self, message):
        assert stated_output_limit(message) is None


class TestTestingSeveralModelsAtOnce:
    """probe_models_concurrently(): every model answered once, errors kept apart."""

    def test_every_model_comes_back_once_with_its_own_report(self, monkeypatch):
        import src.models.capabilities as caps
        from src.models.capabilities import probe_models_concurrently

        monkeypatch.setattr(caps, "testing_target", lambda name, key: (object(), name))
        reports = {n: CapabilityReport() for n in ("a", "b", "c", "d", "e")}
        monkeypatch.setattr(caps, "probe_model_capabilities",
                            lambda name, client, on_progress=None: reports[name])
        seen = {name: (report, error)
                for name, report, error in probe_models_concurrently(list(reports), "k", workers=3)}
        assert set(seen) == set(reports)
        assert all(seen[n] == (reports[n], None) for n in reports)

    def test_a_model_that_cannot_be_tested_is_reported_without_stopping_the_rest(self, monkeypatch):
        import src.models.capabilities as caps
        from src.models.capabilities import probe_models_concurrently

        def target(name, key):
            if name == "gone-endpoint:x":
                raise ValueError("endpoint is not set up")
            return object(), name

        def probe(name, client, on_progress=None):
            if name == "explodes":
                raise RuntimeError("boom")
            return CapabilityReport()

        monkeypatch.setattr(caps, "testing_target", target)
        monkeypatch.setattr(caps, "probe_model_capabilities", probe)
        out = {n: (r, e) for n, r, e in
               probe_models_concurrently(["gone-endpoint:x", "explodes", "fine"], "k")}
        assert out["gone-endpoint:x"] == (None, "endpoint is not set up")
        assert out["explodes"][0] is None and "boom" in out["explodes"][1]
        assert out["fine"][1] is None
