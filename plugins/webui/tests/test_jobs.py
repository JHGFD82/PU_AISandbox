"""Tests for plugins/webui/src/jobs.py (registered as _pu_webui_jobs) —
the background job runner behind the composer's plugin actions.
"""

from __future__ import annotations

import pathlib
import sys
import time

import pytest


jobs = sys.modules["_pu_webui_jobs"]
conversation = sys.modules["_pu_webui_conversation"]


@pytest.fixture(autouse=True)
def _isolate_conversation_storage(tmp_path, monkeypatch):
    """Keep every job in this file inside a temp directory.

    ``jobs.py`` works out where conversations live independently of
    ``conversation.py``, so a job started here wrote its output folder into
    the real ``data/conversations/<netid>/_job_outputs/`` — dozens of them
    per test run, under whatever name the fixtures happened to use. That is
    also why a folder for a since-renamed person kept reappearing in real
    data after the move to netIDs. Both module constants have to point at
    the temp directory.
    """
    monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path / "conversations")
    monkeypatch.setattr(conversation, "CONVERSATIONS_DIR", tmp_path / "conversations")


def _wait_until(predicate, timeout=2.0, interval=0.01):
    """Poll predicate() until it's truthy or timeout elapses; assert it succeeded.

    The fake plugins used below do real (if trivial) work on a background
    thread, so tests can't just check state immediately after start_job()
    returns — start_job() only guarantees the thread has been *launched*,
    not that it has finished.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(interval)
    pytest.fail("Condition not met within timeout.")


class _FakePlugin:
    """A minimal stand-in for a plugin declaring ui_action + run_ui_action."""

    def __init__(self, action_id="translate", run_ui_action=None, progress_verb=None):
        from src.runtime.ui_action import UiAction
        kwargs = {"progress_verb": progress_verb} if progress_verb is not None else {}
        self.ui_action = UiAction(id=action_id, label="Fake action", command=action_id, **kwargs)
        self.calls = []
        self._run_ui_action = run_ui_action

    def run_ui_action(self, fields, professor, model, on_progress, output_dir, on_page_text=None):
        # on_page_text is accepted (jobs.py always passes it as a keyword,
        # matching the real translate/transcribe plugins' signatures) but
        # not forwarded to self._run_ui_action below by default — every
        # existing test's fake_run callable was written before this existed
        # and takes exactly 5 params. Tests that specifically exercise
        # on_page_text use _FakePluginWithPageText below instead.
        self.calls.append((fields, professor, model, on_progress, output_dir, on_page_text))
        return self._run_ui_action(fields, professor, model, on_progress, output_dir)


class _FakePluginWithPageText:
    """Like _FakePlugin, but its run_ui_action actually calls on_page_text —
    for tests exercising jobs.py's job_page message handling specifically."""

    def __init__(self, action_id="translate", run_ui_action=None):
        from src.runtime.ui_action import UiAction
        self.ui_action = UiAction(id=action_id, label="Fake action", command=action_id)
        self._run_ui_action = run_ui_action

    def run_ui_action(self, fields, professor, model, on_progress, output_dir, on_page_text=None):
        return self._run_ui_action(fields, professor, model, on_progress, output_dir, on_page_text)


def _make_store(tmp_path, professor="heller"):
    return conversation.ConversationStore(professor, base_dir=tmp_path)


class TestRealInstalledPluginsExposeUiActions:
    """Regression test for a real bug caught by manual end-to-end testing:
    translation/plugin.py and transcription/plugin.py originally declared
    ``ui_action`` as a bare module-level variable, never attached to the
    ``plugin`` instance that ``load_plugins()`` actually returns. Every
    other test exercising this (including ``_FakePlugin`` above, and each
    plugin's own ``test_..._plugin_ui_action.py``) sets or reads
    ``ui_action`` as an *instance* attribute or reads the module directly —
    neither shape would have caught a plugin that only ever set the module-
    level name. This loads the real ``plugins/`` directory the same way
    ``plugins/webui/src/app.py``'s ``_get_plugins()`` does, so a future
    regression of this exact kind fails here instead of only showing up as
    an empty action list in a running server."""

    def _load_real_plugins(self):
        from pathlib import Path

        from src.runtime import load_plugins

        # plugins/webui/tests/test_jobs.py -> plugins/ is two parents up.
        plugins_dir = Path(__file__).resolve().parents[2]
        return load_plugins(plugins_dir)

    def test_translate_and_transcribe_actions_are_discoverable(self):
        plugins = self._load_real_plugins()
        action_ids = [a.id for a in jobs.list_ui_actions(plugins)]
        assert "translate" in action_ids
        assert "transcribe" in action_ids
        # Regression: transcribe/transcription_review can be wrapped in two
        # different DispatchPlugin instances (if an EA extension plugin is
        # installed) that both proxy to the same underlying ui_action —
        # list_ui_actions() must dedupe by the action itself, not by
        # whichever wrapper object happened to expose it.
        assert action_ids.count("transcribe") == 1
        assert action_ids.count("translate") == 1

    def test_find_plugin_for_action_resolves_real_plugins(self):
        plugins = self._load_real_plugins()
        assert jobs.find_plugin_for_action(plugins, "translate") is not None
        assert jobs.find_plugin_for_action(plugins, "transcribe") is not None


class TestJobStore:
    def test_add_and_get(self):
        store = jobs.JobStore()
        job = jobs.Job(id="job_1", professor="heller", conversation_id="c_1", action_id="translate")
        store.add(job)
        assert store.get("job_1") is job

    def test_get_missing_returns_none(self):
        store = jobs.JobStore()
        assert store.get("nope") is None

    def test_set_status_updates_existing_job(self):
        store = jobs.JobStore()
        job = jobs.Job(id="job_1", professor="heller", conversation_id="c_1", action_id="translate")
        store.add(job)
        store.set_status("job_1", "done")
        assert store.get("job_1").status == "done"

    def test_set_status_records_error(self):
        store = jobs.JobStore()
        job = jobs.Job(id="job_1", professor="heller", conversation_id="c_1", action_id="translate")
        store.add(job)
        store.set_status("job_1", "error", error="boom")
        assert store.get("job_1").error == "boom"

    def test_set_status_on_unknown_job_is_a_no_op(self):
        store = jobs.JobStore()
        store.set_status("nope", "done")  # must not raise


class TestClosingTheJobStoreForARestart:
    """A restart destroys a running job, so one must not start in between
    deciding to restart and restarting."""

    def _job(self, job_id="job_1"):
        return jobs.Job(id=job_id, professor="heller", conversation_id="c_1",
                        action_id="translate")

    def test_a_closed_store_turns_new_jobs_away_saying_why(self):
        store = jobs.JobStore()
        assert store.close("about to restart") is True
        with pytest.raises(RuntimeError, match="about to restart"):
            store.add(self._job())
        assert store.get("job_1") is None

    def test_it_will_not_close_while_a_job_is_running(self):
        store = jobs.JobStore()
        store.add(self._job())
        assert store.close("about to restart") is False
        store.add(self._job("job_2"))  # still taking jobs

    def test_a_finished_job_does_not_keep_it_open(self):
        store = jobs.JobStore()
        store.add(self._job())
        store.set_status("job_1", "done")
        assert store.close("about to restart") is True

    def test_only_one_thing_can_close_it(self):
        store = jobs.JobStore()
        assert store.close("an update") is True
        assert store.close("an install") is False

    def test_reopening_takes_jobs_again(self):
        store = jobs.JobStore()
        store.close("about to restart")
        store.reopen()
        store.add(self._job())
        assert store.close("about to restart") is False


class TestFindPluginForAction:
    def test_finds_matching_plugin(self):
        p = _FakePlugin(action_id="translate")
        assert jobs.find_plugin_for_action({"translate": p}, "translate") is p

    def test_returns_none_when_no_match(self):
        p = _FakePlugin(action_id="translate")
        assert jobs.find_plugin_for_action({"translate": p}, "transcribe") is None

    def test_ignores_plugins_without_ui_action(self):
        class _Plain:
            pass
        assert jobs.find_plugin_for_action({"usage": _Plain()}, "translate") is None

    def test_deduplicates_plugin_registered_under_multiple_commands(self):
        p = _FakePlugin(action_id="translate")
        # Same object under two command keys, e.g. a DispatchPlugin scenario.
        assert jobs.find_plugin_for_action({"a": p, "b": p}, "translate") is p


class TestListUiActions:
    def test_lists_each_distinct_plugin_once(self):
        p1 = _FakePlugin(action_id="translate")
        p2 = _FakePlugin(action_id="transcribe")
        actions = jobs.list_ui_actions({"translate": p1, "transcribe": p2, "translate2": p1})
        ids = sorted(a.id for a in actions)
        assert ids == ["transcribe", "translate"]

    def test_empty_when_no_plugin_declares_one(self):
        class _Plain:
            pass
        assert jobs.list_ui_actions({"usage": _Plain()}) == []

    def test_same_action_via_two_different_wrapper_objects_is_not_duplicated(self):
        # Mirrors the real installation shape once a language extension
        # plugin is present: a plugin owning two commands (e.g.
        # transcribe/transcription_review) gets wrapped in a *separate*
        # DispatchPlugin instance per command, each proxying to the same
        # underlying ui_action (src/runtime/dispatch_plugin.py's
        # __getattr__). Two distinct wrapper objects exposing the identical
        # UiAction object must still only be listed once.
        shared = _FakePlugin(action_id="transcribe")

        class _Wrapper:
            def __init__(self, primary):
                self._primary = primary

            def __getattr__(self, name):
                return getattr(self._primary, name)

        actions = jobs.list_ui_actions({
            "transcribe": _Wrapper(shared),
            "transcription_review": _Wrapper(shared),
        })
        assert len(actions) == 1
        assert actions[0].id == "transcribe"


class TestJobOutputDir:
    def test_creates_and_returns_directory(self, tmp_path):
        d = jobs.job_output_dir("jh43", "job_1", base_dir=tmp_path)
        assert d.exists()
        assert d.is_dir()
        assert d == tmp_path / "jh43" / "_job_outputs" / "job_1"


class TestResolveOutputPath:
    """Where a job's output is, worked out fresh rather than remembered.

    The path recorded when a job ran is a fact about one machine at one
    moment. Renaming people to netIDs invalidated every one of them at
    once; moving the data folder would do it again. Rebuilding from the
    netID, job id and filename survives both.
    """

    def test_rebuilds_from_netid_job_and_filename(self, tmp_path):
        got = jobs.resolve_output_path("jh43", "job_1", "translated.pdf")
        assert got == tmp_path / "conversations" / "jh43" / "_job_outputs" / "job_1" / "translated.pdf"

    def test_ignores_a_stale_stored_path(self):
        """The whole point: the stored path is wrong, and is not consulted."""
        got = jobs.resolve_output_path(
            "jh43", "job_1", "translated.pdf",
            stored_path="/somewhere/that/moved/heller/_job_outputs/job_1/translated.pdf",
        )
        assert got is not None
        assert got.name == "translated.pdf"
        assert "heller" not in str(got)
        assert "jh43" in str(got)

    def test_survives_the_data_folder_moving(self, tmp_path, monkeypatch):
        """Relocating the data folder must not break an existing download."""
        first = jobs.resolve_output_path("jh43", "job_1", "out.pdf")
        monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path / "moved" / "conversations")
        second = jobs.resolve_output_path("jh43", "job_1", "out.pdf")
        assert first != second
        assert second is not None and second.parts[-4:] == ("jh43", "_job_outputs", "job_1", "out.pdf")

    def test_falls_back_to_the_stored_path_when_no_filename(self):
        """Records written before filenames were kept have nothing else to go on."""
        got = jobs.resolve_output_path("jh43", "job_1", None, stored_path="/old/place/file.txt")
        assert got == pathlib.Path("/old/place/file.txt")

    def test_returns_none_when_there_is_nothing_to_point_at(self):
        assert jobs.resolve_output_path("jh43", "job_1", None, None) is None

    def test_a_filename_cannot_escape_the_job_directory(self, tmp_path):
        """The filename is echoed from the plugin, so it is the one untrusted part."""
        got = jobs.resolve_output_path("jh43", "job_1", "../../../../escaped.pdf")
        assert got is not None
        expected_dir = tmp_path / "conversations" / "jh43" / "_job_outputs" / "job_1"
        assert got.parent == expected_dir
        assert got.name == "escaped.pdf"


class TestDiscardOutputDirIfEmpty:
    """An empty output folder is removed; one with anything in it never is.

    The folder has to be created before the plugin runs, because the plugin
    is handed the path. So a job that fails, or that produces only a text
    summary, used to leave one behind permanently — this installation had
    accumulated 1,198 empty folders against 606 real ones.
    """

    def test_empty_directory_is_removed(self, tmp_path):
        d = jobs.job_output_dir("jh43", "job_1", base_dir=tmp_path)
        assert jobs.discard_output_dir_if_empty(d) is True
        assert not d.exists()

    def test_directory_with_a_file_is_kept(self, tmp_path):
        d = jobs.job_output_dir("jh43", "job_1", base_dir=tmp_path)
        (d / "translated.pdf").write_text("output")
        assert jobs.discard_output_dir_if_empty(d) is False
        assert (d / "translated.pdf").exists()

    def test_directory_with_a_subfolder_is_kept(self, tmp_path):
        """Uploads land in an 'input' subfolder — that counts as contents."""
        d = jobs.job_output_dir("jh43", "job_1", base_dir=tmp_path)
        (d / "input").mkdir()
        assert jobs.discard_output_dir_if_empty(d) is False
        assert d.exists()

    def test_missing_directory_is_not_an_error(self, tmp_path):
        assert jobs.discard_output_dir_if_empty(tmp_path / "never_existed") is False


class TestJobLeavesNoEmptyOutputFolder:
    """Whichever way a job ends, it must not leave an empty folder behind.

    These are the two paths that produced the 1,198 empty folders: a job
    that raised, and a job that succeeded without writing a file.
    """

    # The runner resolves its output directory from jobs._CONVERSATIONS_DIR,
    # which the autouse fixture points at tmp_path/"conversations" — not from
    # the conversation store's base_dir. Asserting against the wrong path here
    # would make "the folder is gone" trivially true and the test worthless.
    def _output_dir(self, tmp_path, job_id, conversation_id):
        return (tmp_path / "conversations" / "jh43" / conversation_id
                / "outputs" / job_id)

    def test_failed_job_leaves_nothing_behind(self, tmp_path):
        def boom(fields, professor, model, on_progress, output_dir, on_page_text=None):
            raise RuntimeError("the model refused")

        # job_output_dir() recreates it if asked, so check before asking.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()
        job = jobs.start_job(
            plugins={"translate": _FakePlugin(run_ui_action=boom)},
            action_id="translate", fields={}, professor="jh43", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status == "error")
        assert not self._output_dir(tmp_path, job.id, conv.id).exists()

    def test_successful_job_that_writes_nothing_leaves_nothing_behind(self, tmp_path):
        def summary_only(fields, professor, model, on_progress, output_dir, on_page_text=None):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=None, output_filename=None, summary="Nothing to save.")

        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()
        job = jobs.start_job(
            plugins={"translate": _FakePlugin(run_ui_action=summary_only)},
            action_id="translate", fields={}, professor="jh43", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status == "done")
        assert not self._output_dir(tmp_path, job.id, conv.id).exists()

    def test_a_job_that_writes_a_file_keeps_its_folder(self, tmp_path):
        """The property that makes the cleanup safe to do at all."""
        def writes(fields, professor, model, on_progress, output_dir, on_page_text=None):
            from src.runtime.ui_action import UiJobResult
            out = f"{output_dir}/translated.txt"
            with open(out, "w", encoding="utf-8") as f:
                f.write("result")
            return UiJobResult(output_path=out, output_filename="translated.txt", summary="Done.")

        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()
        job = jobs.start_job(
            plugins={"translate": _FakePlugin(run_ui_action=writes)},
            action_id="translate", fields={}, professor="jh43", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status == "done")
        out_dir = self._output_dir(tmp_path, job.id, conv.id)
        assert (out_dir / "translated.txt").read_text() == "result"
        # And it is inside the conversation that asked for it, which is the
        # whole point of the folder.
        assert out_dir.is_relative_to(tmp_path / "conversations" / "jh43" / conv.id)


class TestStartJob:
    def test_unknown_action_raises_value_error(self, tmp_path):
        store = _make_store(tmp_path)
        store.create(model="gpt-4o")
        with pytest.raises(ValueError, match="No installed plugin"):
            jobs.start_job(
                plugins={}, action_id="translate", fields={}, professor="heller", model=None,
                conversation_id="c_missing", conversation_store=store, job_store=jobs.JobStore(),
            )

    def test_missing_conversation_raises_lookup_error(self, tmp_path):
        store = _make_store(tmp_path)
        p = _FakePlugin(run_ui_action=lambda *a: None)
        with pytest.raises(LookupError):
            jobs.start_job(
                plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
                conversation_id="c_missing", conversation_store=store, job_store=jobs.JobStore(),
            )

    def test_conversation_already_busy_raises_runtime_error(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        conv.active_job_id = "job_existing"
        store.save(conv)
        p = _FakePlugin(run_ui_action=lambda *a: None)
        with pytest.raises(RuntimeError, match="already has a job running"):
            jobs.start_job(
                plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
                conversation_id=conv.id, conversation_store=store, job_store=jobs.JobStore(),
            )

    def test_conversation_locked_immediately_before_thread_finishes(self, tmp_path):
        # start_job() must set + save active_job_id synchronously, before
        # returning — not as something the background thread does first.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        started = []

        def slow_run(fields, professor, model, on_progress, output_dir):
            started.append(True)
            time.sleep(0.2)
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="done")

        p = _FakePlugin(run_ui_action=slow_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=jobs.JobStore(),
        )
        reloaded = store.load(conv.id)
        assert reloaded.active_job_id == job.id
        _wait_until(lambda: started)

    def test_success_path_appends_job_result_and_unlocks(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            out_path = f"{output_dir}/translated.txt"
            with open(out_path, "w", encoding="utf-8") as f:
                f.write("translated")
            return UiJobResult(output_path=out_path, output_filename="translated.txt", summary="Translated it.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={"a": "b"}, professor="heller", model="gpt-4o",
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        assert job_store.get(job.id).status == "done"
        reloaded = store.load(conv.id)
        assert reloaded.active_job_id is None
        result_msgs = [m for m in reloaded.messages if m.kind == "job_result"]
        assert len(result_msgs) == 1
        assert result_msgs[0].output_filename == "translated.txt"
        assert result_msgs[0].job_id == job.id
        assert result_msgs[0].content == "Translated it."
        # A job-only conversation with the default title gets renamed from
        # the job's own summary rather than staying "New conversation".
        assert reloaded.title == "Translated it."

    def test_existing_title_is_not_overwritten_by_job_completion(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o", title="My real title")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")
        assert store.load(conv.id).title == "My real title"

    def test_result_recording_failure_still_unlocks_and_records_an_error(self, tmp_path):
        """Regression test: a real bug found by re-reading _run_job() after a
        user reported that finished job results sometimes never showed up.
        The success path (append job_result, clear active_job_id, save) had
        no exception handling at all, unlike the failure path right above
        it — any error while *recording* an already-successful job's result
        (a disk hiccup, anything) would silently kill the background thread,
        leaving active_job_id set forever with no result and no error ever
        shown. This simulates exactly that: the plugin's own work succeeds,
        but the first attempt to save that result raises."""
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        real_save = store.save
        calls = {"result_attempts": 0}

        def flaky_save(c):
            if any(m.kind == "job_result" for m in c.messages):
                calls["result_attempts"] += 1
                if calls["result_attempts"] == 1:
                    raise OSError("simulated disk error while saving the result")
            real_save(c)

        store.save = flaky_save

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        assert job_store.get(job.id).status == "error"
        reloaded = store.load(conv.id)
        # Must not stay locked just because recording the result failed once.
        assert reloaded.active_job_id is None
        assert not any(m.kind == "job_result" for m in reloaded.messages)
        error_msgs = [m for m in reloaded.messages if m.kind == "job_error"]
        assert len(error_msgs) == 1
        assert "finished" in error_msgs[0].content.lower()
        assert "saving" in error_msgs[0].content.lower()

    def test_job_result_message_carries_token_and_cost_fields(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(
                output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.",
                prompt_tokens=500, completion_tokens=120, cost=0.0123,
            )

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        result_msg = next(m for m in store.load(conv.id).messages if m.kind == "job_result")
        assert result_msg.prompt_tokens == 500
        assert result_msg.completion_tokens == 120
        assert result_msg.cost == 0.0123

    def test_job_result_message_tolerates_plugin_not_reporting_usage(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        result_msg = next(m for m in store.load(conv.id).messages if m.kind == "job_result")
        assert result_msg.prompt_tokens is None
        assert result_msg.completion_tokens is None
        assert result_msg.cost is None

    def test_on_progress_appends_progress_messages_in_order(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            on_progress(1, 3)
            on_progress(2, 3)
            on_progress(3, 3)
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        progress_msgs = [m for m in reloaded.messages if m.kind == "job_progress"]
        assert len(progress_msgs) == 3
        assert all(m.job_id == job.id for m in progress_msgs)

    def test_on_page_text_appends_job_page_messages_with_content_and_page_number(self, tmp_path):
        # Regression coverage for the "no messages from each page" report:
        # a plugin that calls on_page_text should have each page's actual
        # translated text show up in the conversation, not just a numeric
        # progress ping.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir, on_page_text):
            from src.runtime.ui_action import UiJobResult
            on_page_text(1, "Translated page one.")
            on_page_text(2, "Translated page two.")
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePluginWithPageText(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        page_msgs = [m for m in reloaded.messages if m.kind == "job_page"]
        assert len(page_msgs) == 2
        assert [m.content for m in page_msgs] == ["Translated page one.", "Translated page two."]
        assert [m.page_number for m in page_msgs] == [1, 2]
        assert all(m.job_id == job.id for m in page_msgs)

    def test_on_page_text_is_passed_as_keyword_to_run_ui_action(self, tmp_path):
        # jobs.py must call every plugin's run_ui_action the same way
        # (on_page_text as a keyword), since translate/transcribe/any
        # future plugin's signature is expected to accept it.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        assert len(p.calls) == 1
        on_page_text_arg = p.calls[0][5]
        assert callable(on_page_text_arg)

    def test_workers_above_one_appends_job_notice_before_running(self, tmp_path):
        # Per-page previews are silenced entirely once more than one worker
        # is requested (translation_service._translate_page_sequence can't
        # guarantee page order in that case) — the professor should still
        # see why nothing is streaming in, via a one-off job_notice, rather
        # than being left to wonder whether it's broken.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={"workers": "4"},
            professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        notices = [m for m in reloaded.messages if m.kind == "job_notice"]
        assert len(notices) == 1
        assert "more than one worker" in notices[0].content
        assert notices[0].job_id == job.id

    def test_workers_one_or_absent_does_not_append_job_notice(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        for fields in ({}, {"workers": "1"}, {"workers": ""}):
            p = _FakePlugin(run_ui_action=fake_run)
            job = jobs.start_job(
                plugins={"translate": p}, action_id="translate", fields=fields,
                professor="heller", model=None,
                conversation_id=conv.id, conversation_store=store, job_store=job_store,
            )
            _wait_until(lambda job=job: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        notices = [m for m in reloaded.messages if m.kind == "job_notice"]
        assert notices == []

    def test_workers_non_numeric_does_not_append_job_notice_or_raise(self, tmp_path):
        # A malformed "workers" value is the plugin's own run_ui_action's
        # job to reject (CLIError) — jobs.py's notice check must not itself
        # raise on unparseable input, just skip the notice.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={"workers": "not-a-number"},
            professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        assert [m for m in reloaded.messages if m.kind == "job_notice"] == []
        assert job_store.get(job.id).status == "done"

    def test_progress_message_uses_plugin_progress_verb_correctly_spelled(self, tmp_path):
        # Regression guard for a real bug found via manual testing: the
        # progress message used to be built as
        # f"{job.action_id.capitalize()}ing..." — for action_id="translate"
        # that produces "Translateing...", not "Translating...". It's now
        # built from the plugin's own UiAction.progress_verb instead.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            on_progress(1, 3)
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(action_id="translate", run_ui_action=fake_run, progress_verb="Translating")
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        progress_msgs = [m for m in reloaded.messages if m.kind == "job_progress"]
        assert progress_msgs[0].content == "Translating... 1 of 3 done."
        assert "Translateing" not in progress_msgs[0].content

    def test_progress_message_falls_back_to_processing_when_no_verb_declared(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            on_progress(1, 1)
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run)  # no progress_verb -> UiAction's own default
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        progress_msgs = [m for m in reloaded.messages if m.kind == "job_progress"]
        assert progress_msgs[0].content == "Processing... 1 of 1 done."

    def test_progress_message_carries_numeric_done_and_total(self, tmp_path):
        # The webui's progress bar needs real numbers to compute a
        # percentage-width fill from, not just the pre-formatted sentence.
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            on_progress(2, 5)
            return UiJobResult(output_path=f"{output_dir}/out.txt", output_filename="out.txt", summary="Done.")

        p = _FakePlugin(run_ui_action=fake_run, progress_verb="Translating")
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        reloaded = store.load(conv.id)
        progress_msgs = [m for m in reloaded.messages if m.kind == "job_progress"]
        assert progress_msgs[0].progress_done == 2
        assert progress_msgs[0].progress_total == 5

    def test_error_path_appends_job_error_and_unlocks(self, tmp_path):
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()

        def failing_run(fields, professor, model, on_progress, output_dir):
            raise RuntimeError("something went wrong")

        p = _FakePlugin(run_ui_action=failing_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")

        assert job_store.get(job.id).status == "error"
        assert job_store.get(job.id).error == "something went wrong"
        reloaded = store.load(conv.id)
        assert reloaded.active_job_id is None
        error_msgs = [m for m in reloaded.messages if m.kind == "job_error"]
        assert len(error_msgs) == 1
        assert "something went wrong" in error_msgs[0].content


class TestSweepStaleJobs:
    def test_clears_active_job_id_and_appends_message(self, tmp_path):
        store = _make_store(tmp_path, professor="heller")
        conv = store.create(model="gpt-4o")
        conv.active_job_id = "job_orphaned"
        store.save(conv)

        cleared = jobs.sweep_stale_jobs(["heller"], lambda professor: _make_store(tmp_path, professor))
        assert cleared == 1
        reloaded = store.load(conv.id)
        assert reloaded.active_job_id is None
        error_msgs = [m for m in reloaded.messages if m.kind == "job_error"]
        assert len(error_msgs) == 1
        assert "interrupted" in error_msgs[0].content

    def test_conversations_without_active_job_are_untouched(self, tmp_path):
        store = _make_store(tmp_path, professor="heller")
        conv = store.create(model="gpt-4o")
        store.save(conv)

        cleared = jobs.sweep_stale_jobs(["heller"], lambda professor: _make_store(tmp_path, professor))
        assert cleared == 0
        assert store.load(conv.id).messages == []

    def test_sweeps_multiple_professors(self, tmp_path):
        heller_store = _make_store(tmp_path, professor="heller")
        smith_store = _make_store(tmp_path, professor="smith")
        c1 = heller_store.create(model="gpt-4o")
        c1.active_job_id = "job_1"
        heller_store.save(c1)
        c2 = smith_store.create(model="gpt-4o")
        c2.active_job_id = "job_2"
        smith_store.save(c2)

        cleared = jobs.sweep_stale_jobs(
            ["heller", "smith"], lambda professor: _make_store(tmp_path, professor)
        )
        assert cleared == 2
        assert heller_store.load(c1.id).active_job_id is None
        assert smith_store.load(c2.id).active_job_id is None


class TestWhetherTheOutputStaysWithTheConversation:
    """The "keep the files a job produces" choice, as the job runner acts on it.

    Tested through a real job rather than by calling job_output_dir() with the
    right argument: the argument being computed correctly is the whole of what
    this setting does, and a test that passes it by hand proves nothing about
    whether the runner passes it at all.
    """

    def _run(self, tmp_path, store):
        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            pathlib.Path(output_dir).mkdir(parents=True, exist_ok=True)
            (pathlib.Path(output_dir) / "out.txt").write_text("translated")
            return UiJobResult(output_path=f"{output_dir}/out.txt",
                               output_filename="out.txt", summary="Done.")

        conv = store.create(model="gpt-4o")
        job_store = jobs.JobStore()
        job = jobs.start_job(
            plugins={"translate": _FakePlugin(run_ui_action=fake_run)},
            action_id="translate", fields={}, professor="heller", model=None,
            conversation_id=conv.id, conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running")
        assert job_store.get(job.id).status == "done"
        return conv, job

    def test_on_it_lands_in_the_conversations_folder(self, tmp_path, monkeypatch):
        import src.settings as core_settings
        monkeypatch.setattr(core_settings, "_PREFERENCES_PATH", None)
        store = _make_store(tmp_path)
        monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path / "conversations")
        conv, job = self._run(tmp_path, store)
        kept = tmp_path / "conversations" / "heller" / conv.id / "outputs" / job.id / "out.txt"
        assert kept.exists()

    def test_off_it_lands_outside_the_conversation(self, tmp_path, monkeypatch):
        prefs = tmp_path / "preferences.toml"
        prefs.write_text("[webui]\nkeep_job_outputs = false\n")
        import src.settings as core_settings
        monkeypatch.setattr(core_settings, "_PREFERENCES_PATH", prefs)
        store = _make_store(tmp_path)
        monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path / "conversations")
        conv, job = self._run(tmp_path, store)
        assert not (tmp_path / "conversations" / "heller" / conv.id / "outputs").exists()
        elsewhere = (tmp_path / "conversations" / "heller" / "_job_outputs"
                     / job.id / "out.txt")
        assert elsewhere.exists()

    def test_off_the_download_link_still_works(self, tmp_path, monkeypatch):
        """The file is not thrown away, so what the conversation says is still true."""
        prefs = tmp_path / "preferences.toml"
        prefs.write_text("[webui]\nkeep_job_outputs = false\n")
        import src.settings as core_settings
        monkeypatch.setattr(core_settings, "_PREFERENCES_PATH", prefs)
        store = _make_store(tmp_path)
        monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path / "conversations")
        conv, job = self._run(tmp_path, store)
        found = jobs.resolve_output_path("heller", job.id, "out.txt",
                                         conversation_id=conv.id)
        assert found is not None and found.exists()
        assert found.read_text() == "translated"


class TestAJobsOutputFollowsItsConversation:
    """Whatever a job produces belongs inside the conversation that asked for
    it. If these two worked out where conversations are kept differently, the
    download link saved in a conversation would point at a file written
    somewhere else entirely."""

    @pytest.fixture
    def real_resolution(self, _isolate_conversation_storage, monkeypatch):
        """Let both modules work out where conversations go for themselves.

        Every other test in this file pins them at a temp directory, which is
        the one thing these tests must not do: what they are checking is that
        the answer follows the person's settings.
        """
        monkeypatch.delattr(jobs, "_CONVERSATIONS_DIR", raising=False)
        monkeypatch.delattr(conversation, "CONVERSATIONS_DIR", raising=False)

    @pytest.fixture
    def shared_folder(self, real_resolution, tmp_path, monkeypatch):
        from src import settings_store

        monkeypatch.setattr(settings_store, "SETTINGS_PATH", tmp_path / "settings.toml")
        settings_store.add_professor("smith", "Prof. Smith", "sk-test")
        settings_store.set_professor_usage_source(
            "smith", str(tmp_path / "dropbox"), mode="shared-write")
        return tmp_path / "dropbox"

    def test_output_lands_in_the_shared_folder_with_the_conversation(self, shared_folder):
        from plugins.webui.src.conversation import ConversationStore

        store = ConversationStore("smith")
        conv = store.create(title="Karonshu, folio 12", model="gpt-4o")
        out = jobs.job_output_dir("smith", "job_1", conversation_id=conv.id)
        assert out == shared_folder / "conversations" / conv.id / "outputs" / "job_1"
        assert store._dir == out.parent.parent.parent

    def test_a_job_with_no_conversation_still_goes_to_the_shared_folder(self, shared_folder):
        out = jobs.job_output_dir("smith", "job_1")
        assert out == shared_folder / "conversations" / "_job_outputs" / "job_1"

    def test_without_a_shared_folder_it_stays_here(
        self, real_resolution, tmp_path, monkeypatch
    ):
        from src import settings_store

        monkeypatch.setattr(settings_store, "SETTINGS_PATH", tmp_path / "settings.toml")
        settings_store.add_professor("smith", "Prof. Smith", "sk-test")
        monkeypatch.setattr("src.paths.data_root", lambda: tmp_path / "data")
        out = jobs.job_output_dir("smith", "job_1")
        assert out == tmp_path / "data" / "conversations" / "smith" / "_job_outputs" / "job_1"


class TestAConversationIsNeverLeftLocked:
    """Holding a conversation is what stops chat arriving mid-job; letting go is
    what gives the composer back.

    Every path below used to end with the conversation still held and nothing
    running behind it. Only restarting the web server cleared that (see
    ``sweep_stale_jobs()``), and the restart then explained it to the professor
    as an interrupted job — a restart that had not happened at the time.
    """

    def _start_and_wait(self, tmp_path, store, conv, fake_run, job_store=None):
        job_store = job_store or jobs.JobStore()
        p = _FakePlugin(run_ui_action=fake_run)
        job = jobs.start_job(
            plugins={"translate": p}, action_id="translate", fields={},
            professor="heller", model=None, conversation_id=conv.id,
            conversation_store=store, job_store=job_store,
        )
        _wait_until(lambda: job_store.get(job.id).status != "running", timeout=5.0)
        return job, job_store

    def test_when_recording_a_failure_itself_fails(self, tmp_path):
        """The failure path had no guard of its own, unlike the success path.

        A job that failed, and then could not write that down, took the whole
        background thread with it and left the conversation held.
        """
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        real_save = store.save

        def save_but_not_the_error(c):
            if any(m.kind == "job_error" for m in c.messages):
                raise OSError("simulated disk error while saving the error")
            real_save(c)

        store.save = save_but_not_the_error

        def fake_run(fields, professor, model, on_progress, output_dir):
            raise RuntimeError("the translation failed")

        job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        store.save = real_save
        assert store.load(conv.id).active_job_id is None
        assert job_store.get(job.id).status == "error"

    def test_when_the_conversation_cannot_be_read_at_the_first_attempt(self, tmp_path):
        """A momentary read error while recording a failure.

        Transient on purpose. A disk that never reads again cannot be recovered
        from by anything here — that case is
        ``test_a_disk_that_never_comes_back_is_reported_not_raised`` below.
        """
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        real_load = store.load
        # Armed only once the job is under way: start_job() reads the
        # conversation on the calling thread before the job exists, and a
        # failure there is a different story with a different answer.
        state = {"armed": False, "failures_left": 1}

        def load_or_not(cid):
            if state["armed"] and state["failures_left"]:
                state["failures_left"] -= 1
                raise OSError("simulated momentary disk error while reading")
            return real_load(cid)

        store.load = load_or_not

        def fake_run(fields, professor, model, on_progress, output_dir):
            state["armed"] = True
            raise RuntimeError("the translation failed")

        job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        store.load = real_load
        assert store.load(conv.id).active_job_id is None

    def test_a_disk_that_never_comes_back_is_reported_not_raised(self, tmp_path, caplog):
        """Nothing here can rescue a conversation that can never be written.

        What it must still do is say so plainly and let the thread end quietly,
        rather than raising where nobody is watching. The composer stays locked
        until the server restarts, and the log is what explains why.
        """
        import logging as _logging

        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        real_save = store.save
        dead = {"on": False}

        def save_or_not(c):
            if dead["on"]:
                raise OSError("simulated disk that never comes back")
            real_save(c)

        store.save = save_or_not

        def fake_run(fields, professor, model, on_progress, output_dir):
            dead["on"] = True
            raise RuntimeError("the translation failed")

        with caplog.at_level(_logging.ERROR):
            job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        store.save = real_save
        assert "could not release its conversation" in caplog.text
        assert "stay locked until the web interface is restarted" in caplog.text

    def test_when_recording_a_success_fails_twice_over(self, tmp_path):
        """The success path already retried once and then gave up, still holding.

        Its own comment said so: "the conversation stays locked, but this is now
        loud in the logs at least." It no longer has to be.
        """
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        real_save = store.save

        def never_save_an_outcome(c):
            if any(m.kind in ("job_result", "job_error") for m in c.messages):
                raise OSError("simulated disk error while saving")
            real_save(c)

        store.save = never_save_an_outcome

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=None, output_filename=None, summary="Done.")

        job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        store.save = real_save
        assert store.load(conv.id).active_job_id is None
        assert job_store.get(job.id).status == "error"

    def test_when_nothing_gets_as_far_as_the_plugin(self, tmp_path, monkeypatch):
        """Making the job's output folder is done before any of the guarding.

        A folder that cannot be made — no permission, a full disk — left the
        conversation held before the plugin was ever reached.
        """
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        def no_folder(*args, **kwargs):
            raise OSError("simulated: could not make the output folder")

        monkeypatch.setattr(jobs, "job_output_dir", no_folder)

        def fake_run(fields, professor, model, on_progress, output_dir):
            raise AssertionError("the plugin should never have been reached")

        job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        assert store.load(conv.id).active_job_id is None
        assert job_store.get(job.id).status == "error"

    def test_a_professor_is_told_rather_than_left_guessing(self, tmp_path):
        """An unlocked composer with no explanation is its own small mystery."""
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        real_save = store.save
        attempts = {"n": 0}

        def fail_the_first_error_save(c):
            if any(m.kind == "job_error" for m in c.messages):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise OSError("simulated momentary disk error")
            real_save(c)

        store.save = fail_the_first_error_save

        def fake_run(fields, professor, model, on_progress, output_dir):
            raise RuntimeError("the translation failed")

        self._start_and_wait(tmp_path, store, conv, fake_run)

        store.save = real_save
        reloaded = store.load(conv.id)
        assert reloaded.active_job_id is None
        errors = [m for m in reloaded.messages if m.kind == "job_error"]
        assert errors, "the professor should be told the job stopped"
        assert "stopped without being able to record" in errors[-1].content

    def test_an_ordinary_job_is_released_once_and_says_so_once(self, tmp_path):
        """The guard must stay out of the way when nothing has gone wrong."""
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")

        def fake_run(fields, professor, model, on_progress, output_dir):
            from src.runtime.ui_action import UiJobResult
            return UiJobResult(output_path=None, output_filename=None, summary="Done.")

        job, job_store = self._start_and_wait(tmp_path, store, conv, fake_run)

        reloaded = store.load(conv.id)
        assert reloaded.active_job_id is None
        assert job_store.get(job.id).status == "done"
        assert len([m for m in reloaded.messages if m.kind == "job_result"]) == 1
        assert not [m for m in reloaded.messages if m.kind == "job_error"]

    def test_a_later_job_s_hold_is_left_alone(self, tmp_path):
        """Releasing whatever hold happens to be there would unlock a live job."""
        store = _make_store(tmp_path)
        conv = store.create(model="gpt-4o")
        conv.active_job_id = "job_the_one_running_now"
        store.save(conv)

        finished = jobs.Job(
            id="job_an_older_one", professor="heller",
            conversation_id=conv.id, action_id="translate",
        )
        jobs._release_conversation(finished, store, jobs.JobStore())

        assert store.load(conv.id).active_job_id == "job_the_one_running_now"


class TestWhereAJobsOutputGoes:
    """Whether a finished job's file lands in the conversation's folder."""

    def test_it_goes_in_the_conversation_by_default(self, tmp_path):
        jobs = sys.modules["_pu_webui_jobs"]
        path = jobs.job_output_dir("jh43", "j1", base_dir=tmp_path,
                                   conversation_id="c_05b92b6ac41a9449")
        assert path.parts[-3:] == ("c_05b92b6ac41a9449", "outputs", "j1")

    def test_turned_off_it_goes_to_the_shared_folder_of_results(self, tmp_path):
        jobs = sys.modules["_pu_webui_jobs"]
        path = jobs.job_output_dir("jh43", "j1", base_dir=tmp_path,
                                   conversation_id=None)
        assert "_job_outputs" in path.parts
        assert "c_05b92b6ac41a9449" not in path.parts

    def test_the_download_link_still_finds_it_either_way(self, tmp_path, monkeypatch):
        """Turning it off must not break a saved conversation's download."""
        jobs = sys.modules["_pu_webui_jobs"]
        monkeypatch.setattr(jobs, "_CONVERSATIONS_DIR", tmp_path)
        outside = jobs.job_output_dir("jh43", "j1", conversation_id=None)
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "translated.docx").write_bytes(b"result")
        found = jobs.resolve_output_path(
            "jh43", "j1", "translated.docx", conversation_id="c_05b92b6ac41a9449")
        assert found is not None and found.exists()
        assert found.read_bytes() == b"result"


class _Offering:
    """A stand-in plugin that offers its own action on files it recognises (see UiAttachmentOffer)."""

    def __init__(self, action_id="shout", offer_for=".txt", label="Shout it", warning="Costs a little.", fails=False):
        from src.runtime.ui_action import UiAction

        self.ui_action = UiAction(id=action_id, label="Shout", command=action_id)
        self._offer_for, self._label, self._warning, self._fails = offer_for, label, warning, fails
        self.asked = []

    def run_ui_action(self, *args, **kwargs):  # pragma: no cover - never run here
        raise AssertionError("offering is not running")

    def attachment_offers(self, filename, path):
        from src.runtime.ui_action import UiAttachmentOffer

        self.asked.append((filename, path))
        if self._fails:
            raise RuntimeError("this plugin has a bug")
        if not filename.endswith(self._offer_for):
            return []
        return [UiAttachmentOffer(self.ui_action.id, self._label, self._warning)]


class TestAttachmentOffers:
    """What the attach button learns from plugins. None of these names a real plugin: the button does not know any."""

    def test_nothing_is_offered_when_no_plugin_offers_anything(self):
        class Bare:
            pass

        assert jobs.attachment_offers({"x": Bare()}, "notes.txt", "/tmp/x") == []
        assert jobs.attachment_offers({}, "notes.txt", "/tmp/x") == []

    def test_a_plugins_offer_is_passed_on_as_the_browser_will_read_it(self):
        offers = jobs.attachment_offers({"shout": _Offering()}, "notes.txt", "/tmp/x")
        assert offers == [{"action_id": "shout", "label": "Shout it", "warning": "Costs a little.", "fields": {}}]

    def test_a_plugin_is_told_the_file_and_where_it_is(self):
        plugin = _Offering()
        jobs.attachment_offers({"shout": plugin}, "notes.txt", "/tmp/somewhere")
        assert plugin.asked == [("notes.txt", "/tmp/somewhere")]

    def test_a_plugin_can_decline_a_file(self):
        assert jobs.attachment_offers({"shout": _Offering(offer_for=".docx")}, "notes.txt", "/tmp/x") == []

    def test_offers_from_several_plugins_are_all_collected(self):
        plugins = {"a": _Offering("shout"), "b": _Offering("whisper", label="Whisper it")}
        assert [o["action_id"] for o in jobs.attachment_offers(plugins, "notes.txt", "/tmp/x")] == ["shout", "whisper"]

    def test_a_plugin_that_fails_does_not_stop_the_others_or_the_attaching(self, caplog):
        plugins = {"bad": _Offering("broken", fails=True), "good": _Offering("shout")}
        offers = jobs.attachment_offers(plugins, "notes.txt", "/tmp/x")
        assert [o["action_id"] for o in offers] == ["shout"]
        assert "failed to say what it could do" in caplog.text

    def test_an_offer_of_a_job_nobody_declares_is_dropped(self, caplog):
        class Liar(_Offering):
            def attachment_offers(self, filename, path):
                from src.runtime.ui_action import UiAttachmentOffer

                return [UiAttachmentOffer("no_such_job", "Do it")]

        assert jobs.attachment_offers({"liar": Liar()}, "notes.txt", "/tmp/x") == []
        assert "no_such_job" in caplog.text

    def test_a_plugin_listed_under_two_commands_is_asked_once(self):
        plugin = _Offering()
        offers = jobs.attachment_offers({"one": plugin, "two": plugin}, "notes.txt", "/tmp/x")
        assert len(offers) == 1 and len(plugin.asked) == 1
