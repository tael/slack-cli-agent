"""Application wiring: the layer that builds the whole object graph from one Profile.

These tests check that the modules are actually connected, not that each part works.
Wrong wiring passes every component test while the process does nothing.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sqlite3
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest

from slack_cli_agent.auth.policy import AccessExtension
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ingress import IngressService
from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.core.spawn import ThreadTaskSpawner
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.core.worker import Worker
from slack_cli_agent.engine.runner import (
    DirectInvoker,
    EngineRunner,
    FallbackEngine,
    FallbackInvoker,
)
from slack_cli_agent.engine.transcript import (
    ClaudeTranscriptReader,
    CodexTranscriptReader,
    NullTranscriptReader,
)
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard
from slack_cli_agent.learning.analyzer import ProposalAnalyzer
from slack_cli_agent.learning.batch import BatchReport
from slack_cli_agent.plugin.base import BotPlugin
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.sections import CompositionContext, PromptSection, RosterSection
from slack_cli_agent.reliability.connection import ConnectionKind
from slack_cli_agent.reliability.watchresult import WatchOutcome
from slack_cli_agent.review.base import ReviewProgressPort, ReviewTarget
from slack_cli_agent.slack.review_ports import ReviewProgressDisplay
from slack_cli_agent.slack.transcript import CurrentMessage


class FakeSlackClient:
    """Slack SDK double; it also shows the assembly never calls the real API."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # Real Slack returns the DM channel id from conversations.open.
        self.open_channel = "D_FAKE"
        self.channel_names: dict[str, str] = {}
        self.channel_info_error = ""

    def _record(self, name: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((name, kwargs))
        if name == "conversations_open":
            return {"ok": True, "channel": {"id": self.open_channel}}
        if name == "chat_postMessage":
            return {"ok": True, "ts": "1.1"}
        return {"ok": True}

    # Declared explicitly: with only __getattr__, patching a misspelled name would pass silently.
    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("auth_test", **kwargs)

    def users_info(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("users_info", **kwargs)

    def conversations_info(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_info", **kwargs)
        if self.channel_info_error:
            raise RuntimeError(self.channel_info_error)
        return {"channel": {"name": self.channel_names.get(str(kwargs.get("channel", "")), "")}}

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> dict[str, Any]:
            return self._record(name, **kwargs)

        return call


def write_profile(tmp_path: Path, **overrides: Any) -> Profile:
    binary = tmp_path / "bin" / "fake-engine"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    data: dict[str, Any] = {
        "name": "testbot",
        "display_name": "시험봇",
        "primary_engine": {"type": "claude", "binary": str(binary), "model": "model-a"},
        "state_dir": str(tmp_path / "state"),
        "work_root": str(tmp_path / "work"),
        "owner_user_id": "U_OWNER",
        "troubleshoot_channel": "C_TROUBLE",
    }
    data.update(overrides)
    return Profile.from_dict(data)


@pytest.fixture
def client() -> FakeSlackClient:
    return FakeSlackClient()


@pytest.fixture
def profile(tmp_path: Path) -> Profile:
    return write_profile(tmp_path)


@pytest.fixture
def app(profile: Profile, client: FakeSlackClient) -> Application:
    return Application(profile, client)


class RecordingGuard(OutputGuard):
    name = "recording"

    def __init__(self) -> None:
        self.seen: list[GuardContext] = []

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        self.seen.append(ctx)
        return GuardResult(body=body, changed=False)


class MarkerSection(PromptSection):
    def applies_to(self, ctx: CompositionContext) -> bool:
        return True

    def render(self, ctx: CompositionContext) -> str:
        return "플러그인 절"


class MarkerExtension(AccessExtension):
    def decide(self, *args: Any, **kwargs: Any) -> Any:
        return None


class MarkerPlugin(BotPlugin):
    name = "marker"

    def __init__(self, guard: OutputGuard, section: PromptSection, extension: AccessExtension) -> None:
        self._guard = guard
        self._section = section
        self._extension = extension

    def output_guards(self):
        return (self._guard,)

    def prompt_sections(self):
        return (self._section,)

    def access_extensions(self):
        return (self._extension,)


class TestStateSetup:
    def test_assembly_creates_the_state_directory(self, profile: Profile, client: FakeSlackClient) -> None:
        Application(profile, client)
        assert profile.paths.root.is_dir()
        assert profile.paths.prompts.is_dir()

    def test_constructor_alone_does_not_call_slack(self, profile: Profile, client: FakeSlackClient) -> None:
        """If construction needs the network, neither preflight nor tests can run without Slack."""
        Application(profile, client)
        assert client.calls == []

    def test_pipeline_assembly_does_not_call_slack_either(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        Application(profile, client).pipeline()
        assert client.calls == []

    def test_looks_up_bot_user_id_only_once(self, profile: Profile, client: FakeSlackClient) -> None:
        """One failed lookup would leave a single part with an empty id, so self-message
        verdicts would differ from part to part.
        """
        application = Application(profile, client)
        application.ingress()
        application.worker()
        # Identity is fetched on the first verdict, not at construction, so force several.
        application.identity.is_self({"bot_id": "B_X"})
        application.identity.is_mentioned("<@U_X> 질문")
        assert [name for name, _ in client.calls].count("auth_test") == 1

    def test_settings_are_overlaid_by_profile_config(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"max_concurrent": 3})
        application = Application(profile, client)
        assert application.settings.max_concurrent == 3

    def test_an_unknown_config_key_is_ignored(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"없는키": 1})
        assert Application(profile, client).settings.max_concurrent == 10

    def test_review_and_worker_share_concurrency_upper_bound(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"max_concurrent": 1})
        ingress_app = Application(profile, client)
        worker_app = Application(profile, client)
        review = ingress_app.review_tasks()["dango"]._slots
        requests = worker_app.worker()._slots
        assert review is not None and requests is not None
        held = review.acquire(timeout=0)
        assert held is not None
        assert requests.acquire(timeout=0) is None
        review.release(held)

    def test_applies_db_schema(self, app: Application) -> None:
        version = app.database.connect().execute("PRAGMA user_version").fetchone()[0]
        assert int(version) > 0


class TestSingletons:
    """Asking for the same thing twice must give the same object.

    A fresh gateway each time would register handlers on one object and connect another,
    so no handler would ever fire.
    """

    def test_gateway_is_the_same_object(self, app: Application) -> None:
        assert app.gateway() is app.gateway()

    def test_the_intake_is_the_same_object(self, app: Application) -> None:
        assert app.ingress() is app.ingress()

    def test_pipeline_is_the_same_object(self, app: Application) -> None:
        assert app.pipeline() is app.pipeline()

    def test_name_resolver_is_same_object(self, app: Application) -> None:
        assert app.names is app.names

    def test_worker_is_made_new_on_each_call(self, app: Application) -> None:
        assert app.worker("w1") is not app.worker("w2")

    def test_restart_requester_is_same_standard_as_owner_verdict(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Only an OWNER verdict counts: a controller is GENERAL and gets no owner tools."""
        app = Application(write_profile(tmp_path, controller_user_ids=["U_PEER"]), client)
        requester_ok = app.worker("w1")._requester_ok
        assert requester_ok is not None

        def verdict(user: str) -> bool:
            return requester_ok(RequestContext(channel="C1", user=user, ts="1.0", thread_ts="1.0", text=""))

        assert verdict("U_OWNER") is True
        assert verdict("U_PEER") is False
        assert verdict("U_OTHER") is False
        assert verdict("") is False


class TestWiring:
    def test_intake_registers_three_kinds_of_handlers_on_the_gateway(self, app: Application) -> None:
        gateway = app.gateway()
        app.ingress().register(gateway)
        assert gateway.handler_count("app_mention") == 1
        assert gateway.handler_count("message") == 2
        assert gateway.handler_count("reaction_added") == 1

    def test_the_unregistered_channel_owner_call_is_wired_into_intake(self, app: Application) -> None:
        """Without it, a mention in an unregistered channel goes unanswered again."""
        access = app.ingress()._access
        assert access._notice_log is not None
        assert access._owner_user_id == app._profile.owner_user_id
        assert access._bot_name == app._profile.display_name
        assert access._notify_owner is not None

    def test_the_thread_executor_is_wired_into_intake(self, app: Application) -> None:
        """An InlineTaskSpawner here would let a review block the socket handler."""
        assert isinstance(app.ingress()._spawn, ThreadTaskSpawner)

    def test_worker_service_has_startup_catchup(self, app: Application) -> None:
        """A mention arriving during a restart leaves no event and no failure record, so a
        startup sweep is the only thing that can pick it up."""
        group = app.worker_services(app.worker())
        assert "startup_catchup" in group.runner_names


    def test_startup_catchup_first_round_runs_as_soon_as_executor_is_up(self, app: Application) -> None:
        """The worker command does no synchronous catchup, so this first tick is it."""
        import threading

        from slack_cli_agent.reliability.catchup import CatchupReport

        swept = threading.Event()

        class catchup_record:
            def catch_up(self, channels: list[str], window_sec: float | None = None) -> object:
                swept.set()
                return CatchupReport(missed=[], skipped=[], unchecked_channels=[])

        runner = app.startup_catchup_runner(catchup_record())  # type: ignore[arg-type]
        assert runner.initial_delay_sec == 0
        runner.start()
        try:
            assert swept.wait(timeout=2)
        finally:
            runner.stop()
            runner.join(timeout=2)

    def test_intake_and_the_worker_share_the_same_queue(self, app: Application) -> None:
        ingress = app.ingress()
        worker = app.worker()
        assert ingress._queue is worker._queue

    def test_worker_handler_is_pipeline(self, app: Application) -> None:
        worker = app.worker()
        assert worker._handler is app.pipeline()

    def test_the_type_of_the_built_ones(self, app: Application) -> None:
        assert isinstance(app.ingress(), IngressService)
        assert isinstance(app.pipeline(), RequestPipeline)
        assert isinstance(app.worker(), Worker)

    def test_worker_id_is_passed_along(self, app: Application) -> None:
        assert app.worker("worker-2")._worker_id == "worker-2"

    def test_reaction_marker_goes_into_pipeline(self, app: Application) -> None:
        """Without it no in-progress or done reaction is ever added."""
        assert app.pipeline()._reactions is not None

    def test_pipeline_knows_owner_id(self, app: Application) -> None:
        assert app.pipeline()._owner_user_id == "U_OWNER"


class TestEngine:
    def test_without_a_fallback_only_the_primary_engine_is_used(self, app: Application) -> None:
        assert not isinstance(app.engine, FallbackEngine)
        assert app.engine.spec.model == "model-a"

    def test_with_a_fallback_it_is_wrapped_in_fallback_engine(self, tmp_path: Path, client: FakeSlackClient) -> None:
        binary = tmp_path / "bin" / "fake-engine"
        profile = write_profile(
            tmp_path,
            fallback_engine={"type": "codex", "binary": str(binary), "model": "model-b"},
        )
        assert isinstance(Application(profile, client).engine, FallbackEngine)

    def test_an_unknown_engine_kind_is_a_config_error(self, tmp_path: Path, client: FakeSlackClient) -> None:
        from slack_cli_agent.core.errors import ConfigError

        binary = tmp_path / "bin" / "fake-engine"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("", encoding="utf-8")
        profile = write_profile(
            tmp_path, primary_engine={"type": "없는엔진", "binary": str(binary), "model": "m"}
        )
        with pytest.raises(ConfigError):
            _ = Application(profile, client).engine


class TestNameWiring:
    """Are display names and the plain-handle roster actually connected?

    Without the link the prompt gets raw user ids and no plain handle becomes a real mention.
    """

    def test_name_resolver_enters_pipeline(self, app: Application, client: FakeSlackClient) -> None:
        client.users_info = lambda user: {  # type: ignore[method-assign, assignment, misc]
            "user": {"profile": {"real_name": "홍길동"}, "name": "gildong"}
        }
        assert app.pipeline()._name_resolver("U_ASKER") == "홍길동"

    def test_name_tag_enters_pipeline(self, app: Application, client: FakeSlackClient) -> None:
        client.users_info = lambda user: {  # type: ignore[method-assign, assignment, misc]
            "user": {"profile": {"real_name": "홍길동"}, "name": "gildong"}
        }
        app.names.resolve("U_ASKER")
        assert app.pipeline()._mention_table() == {"홍길동": "U_ASKER"}

    def test_owner_name_is_preregistered(self, app: Application, client: FakeSlackClient) -> None:
        """The owner must be in the roster before any lookup happens."""
        client.users_info = lambda user: {  # type: ignore[method-assign, assignment, misc]
            "user": {"profile": {"real_name": "주인"}, "name": "owner"}
        }
        assert app.names.resolve("U_OWNER") == "주인"


class TestPlugins:
    def test_plugin_guard_enters_the_pipeline(self, profile: Profile, client: FakeSlackClient) -> None:
        guard = RecordingGuard()
        plugin = MarkerPlugin(guard, MarkerSection(), MarkerExtension())
        application = Application(profile, client, plugins=[plugin])
        assert guard in application.pipeline()._guards._guards

    def test_plugin_prompt_section_enters_the_builder(self, profile: Profile, client: FakeSlackClient) -> None:
        section = MarkerSection()
        plugin = MarkerPlugin(RecordingGuard(), section, MarkerExtension())
        application = Application(profile, client, plugins=[plugin])
        composer = application.pipeline()._composer
        assert isinstance(composer, SystemPromptComposer)
        assert section in composer._sections

    def test_plugin_permission_extension_enters_the_policy(self, profile: Profile, client: FakeSlackClient) -> None:
        extension = MarkerExtension()
        plugin = MarkerPlugin(RecordingGuard(), MarkerSection(), extension)
        application = Application(profile, client, plugins=[plugin])
        assert extension in application.access_policy._extensions

    def test_default_guard_exists_even_without_a_plugin(self, app: Application) -> None:
        assert app.pipeline()._guards._guards


class TestChannels:
    def test_empty_channel_list_gives_empty_list(self, app: Application) -> None:
        assert app.channel_ids() == []

    def test_returns_the_registered_channel_ids(self, profile: Profile, client: FakeSlackClient) -> None:
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"C_ONE": {"name": "하나"}, "C_TWO": {"name": "둘"}}), encoding="utf-8"
        )
        assert sorted(Application(profile, client).channel_ids()) == ["C_ONE", "C_TWO"]

    def test_the_old_channel_id_knowledge_of_a_registered_channel_is_moved_to_the_name(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """Knowledge stored under a channel id before registration stays unread unless the
        migration layer is wired in."""
        profile.paths.learned.mkdir(parents=True, exist_ok=True)
        (profile.paths.learned / "C_ONE.md").write_text("배운 것", encoding="utf-8")
        profile.paths.responses.mkdir(parents=True, exist_ok=True)
        (profile.paths.responses / "C_ONE").mkdir()
        (profile.paths.responses / "C_ONE" / "2026-09-20.md").write_text("응답", encoding="utf-8")
        profile.paths.channels.write_text(
            json.dumps({"C_ONE": {"name": "하나"}}), encoding="utf-8"
        )

        Application(profile, client).channel_ids()

        assert (profile.paths.learned / "하나.md").read_text(encoding="utf-8") == "배운 것"
        assert (profile.paths.responses / "하나" / "2026-09-20.md").exists()


class TestReviewReactions:
    """Reaction paths that call postmortem, debug trace and format review.

    Without the wiring those three exist in code and nothing can call them.
    """

    def test_allowed_reactions_include_the_three_check_emojis(self, app: Application) -> None:
        assert {"dango", "brain", "pencil2"} <= app.ingress()._allowed_reactions

    def test_the_review_emoji_invokes_that_review(self, app: Application, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[ReviewTarget] = []
        task = app.review_tasks()["dango"]
        monkeypatch.setattr(task, "run", called.append)
        app.on_reaction("dango", "C_ONE", "1.0", "U_OWNER")
        assert len(called) == 1
        assert called[0].channel == "C_ONE"
        assert called[0].ts == "1.0"
        assert called[0].by_user == "U_OWNER"

    def test_progress_display_is_connected_to_the_review(self, app: Application) -> None:
        """Built but unwired, a review still emits no progress signal."""
        task = app.review_tasks()["dango"]
        display_mark = task._progress
        assert isinstance(display_mark, ReviewProgressPort), display_mark
        assert isinstance(display_mark, ReviewProgressDisplay), display_mark

    def test_only_postmortem_runs_on_postmortem_model(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Only the postmortem uses the profile postmortem_model. Debug trace and format
        review resolve the review channel model and fall back to the default model, which
        is not an owner model."""
        binary = tmp_path / "bin" / "fake-engine"
        profile = write_profile(tmp_path, primary_engine={
            "type": "claude", "binary": str(binary), "model": "model-a",
            "model_owner": "model-big", "postmortem_model": "model-deep",
        })
        tasks = Application(profile, client).review_tasks()
        assert tasks["dango"]._engine.model == "model-deep"
        assert tasks["brain"]._engine.model == "model-a"
        assert tasks["pencil2"]._engine.model == "model-a"

    def test_debug_and_format_checks_follow_the_report_channel_model(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        binary = tmp_path / "bin" / "fake-engine"
        profile = write_profile(tmp_path, primary_engine={
            "type": "claude", "binary": str(binary), "model": "model-a",
            "model_owner": "model-big",
        })
        ChannelRegistry(profile.paths.channels).update("C_TROUBLE", {"model": "model-ch"})
        tasks = Application(profile, client).review_tasks()
        assert tasks["brain"]._engine.model == "model-ch"
        assert tasks["pencil2"]._engine.model == "model-ch"
        assert tasks["dango"]._engine.model == "model-big"

    def test_the_review_model_changes_without_restart_when_the_channel_config_is_edited(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """review_tasks() is cached on first call, so deciding the model at build time would
        keep the old model until restart even after channels.json changes."""
        binary = tmp_path / "bin" / "fake-engine"
        profile = write_profile(tmp_path, primary_engine={
            "type": "claude", "binary": str(binary), "model": "model-a",
        })
        app = Application(profile, client)
        tasks = app.review_tasks()
        assert tasks["brain"]._engine.model == "model-a"
        ChannelRegistry(profile.paths.channels).update("C_TROUBLE", {"model": "model-ch"})
        bumped = time.time() + 5
        os.utime(profile.paths.channels, (bumped, bumped))
        assert app.review_tasks() is tasks
        assert tasks["brain"]._engine.model == "model-ch"
        assert tasks["pencil2"]._engine.model == "model-ch"

    def test_audit_is_connected_to_all_three_reviews(self, app: Application) -> None:
        """Wiring only one kind leaves the other kinds without duration records."""
        for task in app.review_tasks().values():
            assert task._audit is app.audit()

    def test_engine_issues_new_session_id(self, app: Application) -> None:
        """The session id format differs per engine. Minting it outside only happens to work
        because all three current engines accept UUIDs; an engine with another format breaks
        ordinary conversation."""
        from slack_cli_agent.session.ports import SessionKey

        app.engine.new_session_id = lambda: "엔진이-만든-아이디"  # type: ignore[method-assign]
        decision = app.pipeline()._sessions.resolve(
            SessionKey(scope="thread", key="C1:1.1"), app.engine.name
        )
        assert decision.session_id == "엔진이-만든-아이디"

    def test_watch_queue_is_connected_to_worker(self, app: Application) -> None:
        """Without it, reclaim appends a waiting marker to a message already under watch."""
        assert app.worker()._watch_jobs is app.watch_jobs()

    def test_audit_is_connected_to_the_watch_checker(self, app: Application) -> None:
        """Built but unwired, the watch leaves no record of what it looked at."""
        assert app.watch_checker()._audit is app.audit()

    def test_duplicate_verdict_is_connected_to_the_watch_checker(self, app: Application) -> None:
        """Without both, _superseded is always False and the real answer and the done report
        both stay in the channel."""
        checker = app.watch_checker()
        assert checker._thread_activity is not None
        assert checker._run_supersede_check is not None

    def test_audit_is_connected_to_engine_executor(self, app: Application) -> None:
        """Built but unwired, the guarantee leaves no record."""
        assert app.engine_runner._audit is app.audit()

    def test_the_interrupted_review_reporter_enters_the_intake_services(self, app: Application) -> None:
        """Built but unwired, nothing calls it."""
        names = app.ingress_services(lambda reason: None).runner_names
        assert "stale_review" in names

    def test_format_check_receives_an_existing_correction_command(self, app: Application) -> None:
        """A review prompt that names a command which does not exist finds violations but
        cannot fix the original message."""
        from slack_cli_agent.cli import SlackCliAgent

        command = app.rewrite_command()
        assert sys.executable in command
        assert "-m slack_cli_agent.cli rewrite" in command
        assert "--profile testbot" in command
        assert "rewrite" in SlackCliAgent().command_names()

        target = ReviewTarget(
            channel="C_ONE", ts="1.0", by_user="U_OWNER", channel_name="하나", rich=True
        )
        # The rewrite command is given only with an original-text record; without one it would
        # overwrite the message with the notification preview.
        prompt = app.review_tasks()["pencil2"].build_prompt(
            target, transcript="", flagged="답변", question="", record={"answer": "답변"}
        )
        assert f"{command} --channel C_ONE --update 1.0" in prompt

    def test_correction_command_specifies_directory_where_profile_was_read(
        self, profile: Profile, client: FakeSlackClient, tmp_path: Path
    ) -> None:
        """The default search order reads an env var the engine subprocess is not guaranteed
        to carry."""
        loaded = replace(profile, source_file=tmp_path / "profiles" / "testbot.json")
        command = Application(loaded, client).rewrite_command()
        # The path must stay a single shell argument even with spaces or non-ASCII.
        assert f"--profile-dir {shlex.quote(str(tmp_path / 'profiles'))}" in command

    def test_the_reporter_and_the_check_see_the_same_ledger(self, app: Application) -> None:
        """Separate ledgers split the stall deadline and report a running review as stalled."""
        reporter = app.stale_review_reporter()
        assert reporter._ledger is app.review_tasks()["dango"]._ledger

    def test_an_unknown_emoji_calls_no_check(
        self, app: Application, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Asserting only the absence of side effects detects nothing, so observe a call site."""
        invoked_thing: list[str] = []
        for emoji, task in app.review_tasks().items():
            monkeypatch.setattr(task, "run", lambda _t, name=emoji: invoked_thing.append(name))
        app.on_reaction("thumbsup", "C_ONE", "1.0", "U_OWNER")
        assert invoked_thing == []

    def _check_channel_app(self, profile: Profile, client: FakeSlackClient) -> Application:
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"C_ONE": {"name": "하나", "trusted_users": ["U_TRUSTED"]}}),
            encoding="utf-8",
        )
        return Application(profile, client)

    def _called_item(
        self, app: Application, monkeypatch: pytest.MonkeyPatch, by_user: str
    ) -> list[str]:
        invoked_thing: list[str] = []
        for emoji, task in app.review_tasks().items():
            monkeypatch.setattr(task, "run", lambda _t, name=emoji: invoked_thing.append(name))
        app.on_reaction("dango", "C_ONE", "1.0", by_user)
        return invoked_thing

    def test_check_runs_when_a_channel_trusted_user_attaches_it(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = self._check_channel_app(profile, client)
        assert self._called_item(app, monkeypatch, "U_TRUSTED") == ["dango"]

    def test_check_does_not_run_when_another_human_adds_it(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A review runs with the owner model and owner permissions, so it is expensive."""
        app = self._check_channel_app(profile, client)
        assert self._called_item(app, monkeypatch, "U_STRANGER") == []

    def test_a_trusted_user_in_an_unregistered_conversation_cannot_run_a_check(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reaction path takes the same accepts_request as a normal request. A stale DM
        entry in the channel file would let that DM trusted user run the engine with nothing
        but a reaction."""
        app = self._dm_app(profile, client)
        assert self._called_item_dm(app, monkeypatch, "U_TRUSTED") == []

    def test_owner_also_runs_check_in_dm(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Adding the registration verdict must not also block the owner DM."""
        app = self._dm_app(profile, client)
        assert self._called_item_dm(app, monkeypatch, "U_OWNER") == ["dango"]

    def _dm_app(self, profile: Profile, client: FakeSlackClient) -> Application:
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"D9": {"name": "dm", "trusted_users": ["U_TRUSTED"]}}),
            encoding="utf-8",
        )
        return Application(profile, client)

    def _called_item_dm(
        self, app: Application, monkeypatch: pytest.MonkeyPatch, by_user: str
    ) -> list[str]:
        invoked_thing: list[str] = []
        for emoji, task in app.review_tasks().items():
            monkeypatch.setattr(task, "run", lambda _t, name=emoji: invoked_thing.append(name))
        app.on_reaction("dango", "D9", "1.0", by_user)
        return invoked_thing

    def test_reaction_without_permission_is_rejected_at_once_and_takes_no_slot_even_if_upper_bound_full(
        self,
        tmp_path: Path,
        client: FakeSlackClient,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Claiming a slot before checking permission holds the thread and the slot for
        request_timeout_sec. The whole intake path runs: calling on_reaction alone would
        miss a slot claimed at intake."""
        import time

        from slack_cli_agent.core.spawn import InlineTaskSpawner

        profile = write_profile(
            tmp_path, settings={"max_concurrent": 1, "request_timeout_sec": 3}
        )
        app = self._check_channel_app(profile, client)
        monkeypatch.setattr(
            client, "auth_test", lambda **_: {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}
        )
        ingress = app.ingress()
        ingress._spawn = InlineTaskSpawner()
        pool = app.concurrency_slots()
        held = pool.acquire(timeout=0)
        assert held is not None
        try:
            started = time.monotonic()
            with caplog.at_level(logging.INFO):
                ingress.handle_reaction(
                    {
                        "reaction": "dango",
                        "item": {"type": "message", "channel": "C_ONE", "ts": "1.0"},
                        "item_user": "U_BOT",
                        "user": "U_STRANGER",
                    }
                )
            assert time.monotonic() - started < 1.0
            assert "점검 권한이 없다" in caplog.text
            assert "점검을 시작할 자리가 없다" not in caplog.text
        finally:
            pool.release(held)

    def test_filtered_fact_is_logged(
        self,
        profile: Profile,
        client: FakeSlackClient,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Not running must not look the same as an event that never arrived."""
        app = self._check_channel_app(profile, client)
        with caplog.at_level(logging.INFO):
            self._called_item(app, monkeypatch, "U_STRANGER")
        remainder = [r.getMessage() for r in caplog.records if "점검 권한이 없다" in r.getMessage()]
        assert len(remainder) == 1, [r.getMessage() for r in caplog.records]
        assert "U_STRANGER" in remainder[0]

    def test_an_exception_in_the_review_does_not_escape(
        self, app: Application, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One reaction failure must not stop later event handling."""

        def boom(target: ReviewTarget) -> None:
            raise RuntimeError("점검 실패")

        monkeypatch.setattr(app.review_tasks()["brain"], "run", boom)
        with caplog.at_level(logging.ERROR):
            app.on_reaction("brain", "C_ONE", "1.0", "U_OWNER")

        # A swallowed failure is indistinguishable from one that never happened.
        assert any("점검 실패" in r.getMessage() for r in caplog.records)


class TestConnectionWatch:
    """Is the connection watch actually reading the logs?

    `SocketErrorWatch` is a `logging.Handler`, so which logger it joins is the assembly's job;
    unattached it counts nothing and a dropped socket looks like a watch that never fired.
    """

    def test_attaches_monitor_to_socket_library_logger(self, app: Application) -> None:
        watch = app.connection_watch()
        for name in ("slack_sdk.socket_mode", "slack_bolt"):
            assert watch in logging.getLogger(name).handlers
        app.close()

    def test_watch_is_the_same_object(self, app: Application) -> None:
        assert app.connection_watch() is app.connection_watch()
        app.close()

    def test_attached_watch_counts_reconnect_logs(self, app: Application) -> None:
        watch = app.connection_watch()
        logging.getLogger("slack_sdk.socket_mode").error("Failed to connect")
        assert watch.recent_errors() >= 1
        app.close()

    def test_close_detaches_watch_from_logger(self, app: Application) -> None:
        """Without detaching, handlers pile up as processes come and go."""
        watch = app.connection_watch()
        app.close()
        assert watch not in logging.getLogger("slack_sdk.socket_mode").handlers

    def test_close_does_nothing_when_no_watch_was_made(self, app: Application) -> None:
        """A test that only checks for no exception passes even if close detaches someone else's
        handler."""
        logger = logging.getLogger("slack_sdk.socket_mode")
        others_item = logging.NullHandler()
        logger.addHandler(others_item)
        try:
            app.close()
            assert others_item in logger.handlers
        finally:
            logger.removeHandler(others_item)


class TestHealth:
    def test_builds_connection_checker(self, app: Application) -> None:
        reasons: list[str] = []
        monitor = app.health_monitor(reasons.append)
        assert monitor._watch is app.connection_watch()
        app.close()

    def test_down_when_slack_unreachable(self, app: Application, client: FakeSlackClient) -> None:
        def boom(**kwargs: Any) -> dict:
            raise RuntimeError("연결 실패")

        client.auth_test = boom  # type: ignore[method-assign, assignment, misc]
        monitor = app.health_monitor(lambda reason: None)
        assert monitor.check().kind.name == "DOWN"
        app.close()


class TestClose:
    def test_close_closes_db_connection(self, app: Application) -> None:
        """Calling `connect()` again opens a new connection, so that cannot show it.

        Use the connection object obtained earlier instead.
        """
        conn = app.database.connect()
        app.close()
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_calling_close_twice_raises_no_exception(self, app: Application) -> None:
        app.close()
        app.close()


class TestRoster:
    """Is the handle-to-real-name roster assembled and made known to the prompt?

    Building the updater and never running it leaves no file, and the prompt section stays empty.
    """

    def test_prompt_section_contains_the_roster(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert any(isinstance(s, RosterSection) for s in app._prompt_sections())

    def test_the_roster_updater_writes_to_the_profile_roster_path(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path)
        app = Application.from_profile(profile, client=FakeSlackClient())
        assert app.roster_builder()._output_path == profile.roster_file

    def test_the_roster_updater_is_not_rebuilt_every_time(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.roster_builder() is app.roster_builder()

    def test_update_interval_is_a_config_value(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.roster_refresher()._interval_sec == app.settings.roster_refresh_sec

    def test_updater_is_not_rebuilt_every_time(self, tmp_path: Path) -> None:
        """A new periodic runner each time would start one object and stop another, leaving the
        thread that started first still running."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.roster_refresher() is app.roster_refresher()

    def test_assembly_alone_does_not_call_slack(self, tmp_path: Path) -> None:
        client = FakeSlackClient()
        app = Application.from_profile(write_profile(tmp_path), client=client)
        app.roster_refresher()
        assert not any(name == "users_list" for name, _ in client.calls)

    def test_close_stops_refresher(self, tmp_path: Path) -> None:
        """Without a stop, the daemon thread keeps calling Slack until the process exits."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        refresher = app.roster_refresher()
        refresher.start()
        app.close()
        refresher.join(timeout=5)
        assert not refresher.is_running()


class TestSlowReport:
    """Is the slow-request reporter assembled and put into the pipeline?

    Built but left out of the pipeline, no request passes that path, so no breakdown is reported
    even past the threshold.
    """

    def test_pipeline_receives_reporter(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._slow_reporter is not None

    def test_the_report_channel_comes_from_the_profile(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path, troubleshoot_channel="C_REPORT")
        app = Application.from_profile(profile, client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        assert reporter._troubleshoot_channel == "C_REPORT"

    def test_it_assembles_even_without_a_report_channel(self, tmp_path: Path) -> None:
        """A profile with no report channel is normal for a general package; the reporter then
        returns quietly before the threshold verdict."""
        profile = write_profile(tmp_path, troubleshoot_channel="")
        app = Application.from_profile(profile, client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        assert reporter._troubleshoot_channel == ""

    def test_baseline_value_comes_from_config(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        assert reporter._settings.slow_report_sec == app.settings.slow_report_sec

    def test_session_context_calculator_is_assembled(self, tmp_path: Path) -> None:
        """Without the calculator the usage table has no session row, so the report cannot show
        in advance whether the next request will hit the context limit."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        assert reporter._usage_row_builder._session_context is not None

    def test_context_limit_comes_from_config(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path, settings={"context_limit": {"모델A": 200000}})
        app = Application.from_profile(profile, client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        calculator = reporter._usage_row_builder._session_context
        assert calculator is not None
        assert calculator.compute(app.transcript_reader(), "없는세션", model="모델A").limit == 200000

    def test_usage_exposure_channel_comes_from_config(self, tmp_path: Path) -> None:
        """The profile JSON list must arrive as a frozenset for this row to appear; the default
        is an empty set, so it would appear for no profile."""
        profile = write_profile(
            tmp_path, troubleshoot_channel="C_REPORT", settings={"owner_only_channels": ["C_REPORT"]},
        )
        app = Application.from_profile(profile, client=FakeSlackClient())
        reporter = app.pipeline()._slow_reporter
        assert reporter is not None
        rows = reporter._usage_row_builder.build(
            None, "C_REPORT", reader=app.transcript_reader(), session_id="없는세션", model="모델A",
        )
        assert [row[0] for row in rows] == ["토큰", "세션"]


class TestPerResponseEngineTranscriptReader:
    """Whose records does the report of a fallback response read?

    Format and path differ per engine. Fixing on primary leaves the phase breakdown and usage
    rows of a secondary response empty.
    """

    def _profile(self, tmp_path: Path) -> Profile:
        return write_profile(
            tmp_path,
            fallback_engine={"type": "codex", "binary": "codex", "model": "model-b"},
        )

    def test_default_value_is_primary_reader(self, tmp_path: Path) -> None:
        app = Application(self._profile(tmp_path), FakeSlackClient())
        assert isinstance(app.transcript_reader(), ClaudeTranscriptReader)

    def test_fallback_engine_name_gives_that_engine_reader(self, tmp_path: Path) -> None:
        app = Application(self._profile(tmp_path), FakeSlackClient())
        assert isinstance(app.transcript_reader("codex"), CodexTranscriptReader)

    def test_blank_reader_when_the_engine_is_not_in_the_profile(self, tmp_path: Path) -> None:
        """Raising would lose the whole report of a finished request, and using the primary
        reader would present another engine's numbers as this engine's."""
        app = Application(self._profile(tmp_path), FakeSlackClient())
        # A registered name would make this test silently meaningless once that reader exists.
        reader = app.transcript_reader("등록되지않은엔진")
        assert isinstance(reader, NullTranscriptReader)
        assert reader.read("어떤세션") == []

    def test_same_engine_does_not_rebuild_reader(self, tmp_path: Path) -> None:
        """The phase breakdown and the usage row read the same record; a new reader each time
        reads the same file twice."""
        app = Application(self._profile(tmp_path), FakeSlackClient())
        assert app.transcript_reader("codex") is app.transcript_reader("codex")

    def test_primary_and_fallback_readers_are_not_mixed(self, tmp_path: Path) -> None:
        app = Application(self._profile(tmp_path), FakeSlackClient())
        assert app.transcript_reader() is not app.transcript_reader("codex")


class TestEngineEnvironmentIsolationConnection:
    """Does the engine runner receive the environment isolation policy?

    Without it the engine subprocess inherits the whole parent environment, Slack token and
    other engines' credentials included.
    """

    def _fallback_profile(self, tmp_path: Path) -> Profile:
        return write_profile(
            tmp_path, fallback_engine={"type": "codex", "binary": "codex", "model": "model-b"},
        )

    def test_does_not_embed_policy_in_executor(self, tmp_path: Path) -> None:
        """One policy baked into the runner would run the secondary engine on the primary home."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.engine_runner._environment_policy is None

    def test_the_policy_follows_the_primary_engine_category(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert isinstance(app.engine.environment_policy(), ClaudeEnvironmentPolicy)

    def test_secondary_engine_runs_with_its_own_category_policy(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.environment import CodexEnvironmentPolicy

        app = Application.from_profile(self._fallback_profile(tmp_path), client=FakeSlackClient())
        secondary = app.engine.secondary  # type: ignore[attr-defined]
        assert isinstance(secondary.environment_policy(), CodexEnvironmentPolicy)

    def test_slack_token_is_not_passed_to_engine(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        built = app.engine.environment_policy().build(
            {"PATH": "/usr/bin", "SLACK_BOT_TOKEN": "비밀", "ANTHROPIC_API_KEY": "비밀"}
        )
        assert "ANTHROPIC_API_KEY" not in built
        assert "SLACK_BOT_TOKEN" not in built


class TestPhrasesToEraseGuardConnection:
    """Is the guard that drops lines starting with a configured phrase in the assembly?

    Built but left out of the pipeline, the phrase goes out in the reply as is.
    """

    def test_guards_enter_the_pipeline(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert any(isinstance(g, ConfiguredLineDropGuard) for g in app._guards()._guards)

    def test_configured_phrase_is_actually_removed(self, tmp_path: Path) -> None:
        app = Application.from_profile(
            write_profile(tmp_path, settings={"dropped_line_heads": ["안내가 켜져 있습니다"]}),
            client=FakeSlackClient(),
        )
        result = app._guards().run("본문입니다\n— 안내가 켜져 있습니다", GuardContext())
        assert "안내가 켜져" not in result.body


class TestFigurativeCorrectionGuardConnection:
    """Is the metaphor guard in the assembly, and is the channel small-talk verdict read per
    request?
    """

    def test_guards_enter_the_pipeline(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import FigurativeGuard

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert any(isinstance(g, FigurativeGuard) for g in app._guards()._guards)

    def test_enabling_post_publish_correction_leaves_guard_and_goes_to_pipeline(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import FigurativeGuard

        app = Application.from_profile(
            write_profile(tmp_path, settings={"figurative_check": True, "figurative_after_post": True}),
            client=FakeSlackClient())
        assert not any(isinstance(g, FigurativeGuard) for g in app._guards()._guards)
        assert isinstance(app.pipeline()._post_corrector, FigurativeGuard)

    def test_enabled_passes_stop_hook_correction_environment_per_turn_with_new_path(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import MODE_ENV, OUT_ENV

        app = Application.from_profile(
            write_profile(tmp_path, settings={"figurative_check": True}), client=FakeSlackClient())
        make_env = app.pipeline()._figurative_env
        assert make_env is not None
        first, second = make_env(None), make_env(None)
        assert first[MODE_ENV] == "work" and first[OUT_ENV] != second[OUT_ENV]

    def test_no_stop_hook_correction_when_correction_is_off(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._figurative_env is None

    def test_default_value_is_off_so_body_is_not_changed(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        body = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
        assert app._guards().run(body, GuardContext(channel="C1")).body == body

    def test_an_unregistered_channel_is_a_work_channel(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app._is_chat_channel("C_NONE") is False


class TestPeoplePresentTogetherConnection:
    """Are the participant extractor and its prompt section in the assembly?"""

    def test_section_goes_into_assembly(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import PresentPeopleSection

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert any(isinstance(s, PresentPeopleSection) for s in app._prompt_sections())

    def test_pipeline_receives_extractor(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._participants is not None

    def test_the_linked_thread_extractor_attaches_to_the_pipeline(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._linked_threads is not None




class TestPreSendReconfirmationWiring:
    """Is the pre-send thread recheck in the assembly?

    Without it, words added while the answer is built are missed and the answer posts anyway.
    """

    def test_pipeline_receives_reconfirmer(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._late_addendum is not None

    def test_receives_digest_record_too(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._consumption is not None

    def test_digest_record_shares_same_object(self, tmp_path: Path) -> None:
        """The queue and the pre-send recheck must share one consumed record.

        Separate records let the queue replay what the recheck absorbed, posting the same
        answer twice.
        """
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.consumption is app.pipeline()._consumption


class TestStateRecordConnection:
    """Is there a path that writes process state down to a file?

    Without it nothing outside can see how many requests are in flight, or that it is shutting down.
    """

    def test_recorder_writes_to_state_file(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app.state_snapshot_writer().write()
        written = json.loads(app.profile.paths.state_snapshot.read_text(encoding="utf-8"))
        assert written["inflight"] == 0
        assert "uptime_sec" in written

    def test_the_in_progress_count_is_the_same_counter_as_the_worker(self, tmp_path: Path) -> None:
        """A separate counter in the worker leaves the state file at zero forever."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.worker().inflight is app.inflight

    def test_a_periodic_executor_is_built(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        runner = app.state_snapshot_runner()
        assert runner is not None


class TestWatchQueueConnection:
    """Is the queue that registers watch promises in the pipeline?

    Without it the guard extracts `[[WATCH:]]` tags with nowhere to put them, so only the promise
    goes out and nobody checks.
    """

    def test_pipeline_receives_watch_queue(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._watch_queue is not None

    def test_sees_same_queue_as_state_record(self, tmp_path: Path) -> None:
        """Separate queues make the registered count and the state file disagree."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.pipeline()._watch_queue is app.watch_jobs()


class TestWatchCheckConnection:
    """Is there a path that actually checks registered watches?

    Registration without a check only grows the queue and nobody ever reports.
    """

    def test_confirmer_looks_at_the_same_queue_as_registration(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert app.watch_checker()._queue is app.watch_jobs()

    def test_confirmer_assembly_does_not_call_slack(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        Application(profile, client).watch_checker()
        assert client.calls == []

    def test_the_periodic_executor_runs_at_the_configured_interval(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        runner = app.watch_runner()
        assert runner._interval_sec == app.settings.watch_check_interval_sec

    def test_confirmation_execution_inherits_registration_permission(self, tmp_path: Path, monkeypatch: Any) -> None:
        """The trust level a check prompt runs with is fixed at registration time.

        Downgrading to general here makes a watch registered with owner-only tools fail its
        lookups at check time.
        """
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        # Without prompt files the run ends at file reading rather than assembly, so the
        # composer is replaced by a double.
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        # `engine_runner` builds a new runner per call, so assigning to the returned object
        # does not survive; patch the class instead.
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), WatchOutcome.UNKNOWN)

        assert sent_request[0].trust_level is TrustLevel.OWNER

    def test_confirmation_execution_runs_in_a_new_session(self, tmp_path: Path, monkeypatch: Any) -> None:
        """A check happens long after registration, when the original session may have expired,
        so attempting to resume would fail the run itself."""
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        # Without prompt files the run ends at file reading rather than assembly, so the
        # composer is replaced by a double.
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        # `engine_runner` builds a new runner per call, so assigning to the returned object
        # does not survive; patch the class instead.
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert sent_request[0].resume is False
        assert sent_request[0].prompt.find("배포 확인") >= 0

    def test_confirmation_execution_is_marked_as_a_batch(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """Nobody waits on a watch check. Marking it as a waited-on request consumes the fallback
        recovery probe, so a human request right after a failed probe gets no recovery benefit
        for the whole cycle.
        """
        from slack_cli_agent.engine.base import CallOrigin
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        received: list[Any] = []

        def records_caller(request: Any, origin: CallOrigin = CallOrigin.INTERACTIVE) -> Any:
            received.append(origin)
            return None

        app.engine_invoker.invoke = records_caller  # type: ignore[method-assign, assignment]

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert received == [CallOrigin.BACKGROUND]

    def test_confirmation_execution_session_id_is_made_by_the_engine(self, tmp_path: Path, monkeypatch: Any) -> None:
        """A hand-made session id can mismatch the CLI format with nobody noticing: claude
        rejects such an id with "Invalid session ID".
        """
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        received_request: list[Any] = []
        app._profile.work_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            type(app.engine), "new_session_id", lambda self: "엔진이-만든-값",
        )
        def records_and_returns_true(self: Any, request: Any) -> list[str]:
            received_request.append(request)
            return ["true"]

        monkeypatch.setattr(type(app.engine), "build_command", records_and_returns_true)

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert received_request[0].session_id == "엔진이-만든-값"

    def test_confirmation_execution_includes_the_read_tool(self, tmp_path: Path, monkeypatch: Any) -> None:
        """Omitting allowed_tools leaves the default empty tuple, which is the absence of a
        limit rather than a limit, so the turn runs with no boundary at all.

        Only claude actually enforces the list; codex and gemini do not read allowed_tools.
        This test covers the contents of the request object.
        """
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert "Read" in sent_request[0].tools.names

    def test_confirmation_execution_carries_assurance_requirement(self, tmp_path: Path, monkeypatch: Any) -> None:
        """A watch check skips the pipeline, so without a requirement here nothing enforces tool
        permissions on this path."""
        from slack_cli_agent.engine.capability import ToolRestriction
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert sent_request[0].requirements.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_confirmation_execution_carries_request_correlation_key(self, tmp_path: Path, monkeypatch: Any) -> None:
        """A watch check is an engine run and leaves capability records; without a key those
        records cannot be split by which watch was checked."""
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=7, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert sent_request[0].request_id

    def test_confirmation_execution_does_not_give_the_owner_extra_tools_and_skills(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """A check only reads. Write tools on a watch registered with owner permissions would let
        that turn start new work.
        """
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        app._settings = replace(app.settings, owner_tools=("Bash",))
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), WatchOutcome.UNKNOWN)

        assert "Bash" not in sent_request[0].tools.names
        assert "Skill" not in sent_request[0].tools.names

    def test_confirmation_execution_gets_the_same_reading_scope_as_usual(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """Empty readable_dirs means the engine cannot read those paths; the ordinary path
        (pipeline) passes persona and prompts.
        """
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
        sent_request: list[Any] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: sent_request.append(request),
        )

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None,
        ), WatchOutcome.UNKNOWN)

        assert sent_request[0].readable_dirs == app.pipeline().readable_dirs


class _prompt_assembly_stub:
    """Records the context it was given; the result string alone does not show what was passed."""

    def __init__(self) -> None:
        self.received_context: list[Any] = []

    def compose(self, ctx: Any) -> str:
        self.received_context.append(ctx)
        return "시스템 프롬프트"

    def compose_with_report(self, ctx: Any) -> tuple[str, Any]:
        """Same entry point as the real composer; this is what the pipeline calls."""
        from slack_cli_agent.prompt.composer import PromptBudgetReport

        text = self.compose(ctx)
        return text, PromptBudgetReport(
            budget_bytes=None,
            bytes_before=len(text.encode("utf-8")),
            bytes_after=len(text.encode("utf-8")),
            omitted_document_count=0,
            omitted_document_bytes=0,
        )


class TestOwnMessageVerdict:
    """Telling this bot's words from another bot's words.

    Other Slack bots answer in the same channel. Treating any message with a `bot_id` as ours
    counts their answers as ours, and catchup then drops genuinely unanswered mentions.
    """

    @staticmethod
    def _gives_identity(client: FakeSlackClient, user_id: str = "U_ME", bot_id: str = "B_ME") -> None:
        client.auth_test = lambda **kwargs: {  # type: ignore[method-assign, assignment, misc]
            "ok": True, "user_id": user_id, "bot_id": bot_id,
        }

    def test_other_bots_words_are_not_this_bots_words_compact(self, app: Application, client: FakeSlackClient) -> None:
        self._gives_identity(client)
        assert app._is_self_message({"bot_id": "B_OTHER", "text": "다른 봇의 답"}) is False
        app.close()

    def test_own_bot_id_means_this_bots_speech(self, app: Application, client: FakeSlackClient) -> None:
        self._gives_identity(client)
        assert app._is_self_message({"bot_id": "B_ME", "text": "내 답"}) is True
        app.close()

    def test_without_bot_id_judged_by_user_id(self, app: Application, client: FakeSlackClient) -> None:
        self._gives_identity(client)
        assert app._is_self_message({"user": "U_ME", "text": "내 말"}) is True
        assert app._is_self_message({"user": "U_HUMAN", "text": "사람 말"}) is False
        app.close()

    @staticmethod
    def _lookup_fails(client: FakeSlackClient) -> None:
        def boom(**kwargs: Any) -> dict:
            client.calls.append(("auth_test", kwargs))
            raise RuntimeError("조회 실패")

        client.auth_test = boom  # type: ignore[method-assign, assignment, misc]

    def test_does_not_see_any_bots_words_as_this_bots_words_when_identity_unknown(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        """With no basis for the verdict, going by `bot_id` makes another bot's answer ours.

        Of the two directions of error, lean to the defended one. Taking our own answer for
        someone else's makes catchup try to re-register, which the jobs `(channel, message_ts)`
        unique constraint blocks. Nothing blocks the other direction, and an unanswered mention
        is lost.
        """
        self._lookup_fails(client)
        assert app._is_self_message({"bot_id": "B_ANY"}) is False
        assert app._is_self_message({"user": "U_HUMAN"}) is False
        app.close()

    def test_does_not_cache_identity_lookup_failure_permanently(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """Keeping one failed result forever turns a transient outage into a permanent error."""
        clock_time = [0.0]
        failing = [True]

        def auth_test(**kwargs: Any) -> dict:
            client.calls.append(("auth_test", kwargs))
            if failing[0]:
                raise RuntimeError("조회 실패")
            return {"ok": True, "user_id": "U_ME", "bot_id": "B_ME"}

        client.auth_test = auth_test  # type: ignore[method-assign, assignment, misc]
        application = Application(profile, client, clock=lambda: clock_time[0])
        assert application._is_self_message({"bot_id": "B_ME"}) is False

        failing[0] = False
        clock_time[0] = 999.0
        assert application._is_self_message({"bot_id": "B_ME"}) is True
        assert application._is_self_message({"bot_id": "B_OTHER"}) is False
        application.close()

    def test_no_requery_right_after_failure(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """Re-looking up per verdict multiplies API calls by request count during an outage."""
        self._lookup_fails(client)
        application = Application(profile, client, clock=lambda: 0.0)
        for _ in range(3):
            application._is_self_message({"bot_id": "B_ANY"})
        assert [name for name, _ in client.calls].count("auth_test") == 1
        application.close()

    def test_identity_lookup_is_done_once(self, app: Application, client: FakeSlackClient) -> None:
        """Looking up per verdict multiplies API calls by request count."""
        app._is_self_message({"bot_id": "B_X"})
        app._is_self_message({"user": "U_Y"})
        assert [name for name, _ in client.calls].count("auth_test") == 1
        app.close()


class TestIdentityVerdictConnection:
    """One verdict held by several parts lets the assembly hand the value to only some of them.

    Constructor defaults are empty strings, so a part that is not given the identity falls back
    to the old verdict quietly while its own component tests all pass.
    """

    def test_transcript_restoration_uses_the_identity_of_the_assembly(self, app: Application) -> None:
        """Another bot's words recorded as ours misattribute the speaker in the transcript."""
        assert app._transcript_builder()._identity is app.identity
        app.close()

    def test_event_receipt_uses_assembly_identity(self, app: Application) -> None:
        """Taking a thread with only other bots as one we already joined makes us barge in."""
        listener = app.ingress()._listener
        assert listener._identity is app.identity
        app.close()

    def test_bot_own_verdict_uses_same_identity(self, app: Application) -> None:
        """Different bases per part give different answers for the same message."""
        client = app._client
        client.auth_test = lambda **kwargs: {  # type: ignore[method-assign, assignment, misc]
            "ok": True, "user_id": "U_ME", "bot_id": "B_ME",
        }
        assert app._is_self_message({"bot_id": "B_OTHER"}) is False
        assert app.identity.is_self({"bot_id": "B_OTHER"}) is False
        assert app._is_self_message({"bot_id": "B_ME"}) is True
        app.close()

    def test_same_identity_object_is_reused_repeatedly(self, app: Application) -> None:
        """A new identity per part multiplies lookups and splits failures."""
        assert app.identity is app.identity
        app.close()


class TestConnectionWatchConnection:
    """Counting socket errors and judging on that count are different things.

    With `SocketErrorWatch` on the logger but nothing calling `HealthMonitor.check()`, passing
    the threshold never fires a restart.
    """

    def test_makes_the_watch_periodic_executor(self, app: Application) -> None:
        runner = app.health_runner(lambda reason: None)
        assert runner.thread is None
        app.close()

    def test_the_interval_follows_the_config_value(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"health_interval_sec": 11})
        application = Application(profile, client)
        runner = application.health_runner(lambda reason: None)
        assert runner._interval_sec == 11
        application.close()

    def test_same_checker_is_reused_repeatedly(self, app: Application) -> None:
        """A new monitor per tick loses the outage start time, so recovery is never found."""
        runner = app.health_runner(lambda reason: None)
        assert app.health_runner(lambda reason: None) is runner
        app.close()

    def test_one_round_continues_through_to_restart(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """Building the runner and having it call the verdict and the restart are different."""
        profile = write_profile(tmp_path, settings={"socket_error_limit": 1})
        application = Application(profile, client)
        reason: list[str] = []
        runner = application.health_runner(reason.append)
        # The watch handler sits on the logger, so logging errors is what feeds it.
        watch = application.connection_watch()
        watch.emit(logging.LogRecord("x", logging.ERROR, "f", 1, "on_error invoked", None, None))
        runner._task()
        assert reason and "소켓 오류" in reason[0]
        application.close()

    def test_the_intake_watch_does_not_report_recovery_to_the_owner(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Recovery must be reported on the worker catchup_retry path only. Intake watch sees the
        same transition through its own OutageTracker, so reporting here would send two recovery
        reports that disagree. Intake watch clears the socket record and swallows RECOVERED,
        which works because health_runner discards the return value."""
        reaches = [True]
        application = Application(write_profile(tmp_path), client)
        application._slack_reachable = lambda: reaches[0]  # type: ignore[method-assign]
        reason: list[str] = []
        runner = application.health_runner(reason.append)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()  # recovery tick; intake watch must not report it
        recovery_report = [
            kwargs
            for name, kwargs in client.calls
            if name == "chat_postMessage" and "연결 복구" in str(kwargs)
        ]
        assert recovery_report == [], recovery_report
        assert reason == [], reason  # recovery is not a restart either
        application.close()

    def test_restart_waits_for_request_in_process_to_end(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """Leaving with requests in flight makes those requests vanish unanswered."""
        profile = write_profile(tmp_path, settings={"shutdown_grace_sec": 1})
        application = Application(profile, client)
        application.inflight.enter()
        outgoing_code: list[int] = []
        started = time.monotonic()
        application.self_restarter(exit_process=outgoing_code.append)("소켓 오류 9건")
        assert time.monotonic() - started >= 1.0
        assert outgoing_code == [1]
        application.close()

    def test_no_in_progress_item_means_exit_immediately(self, app: Application) -> None:
        outgoing_code: list[int] = []
        started = time.monotonic()
        app.self_restarter(exit_process=outgoing_code.append)("소켓 오류 9건")
        assert time.monotonic() - started < 0.5
        assert outgoing_code == [1]
        app.close()

    def test_leaves_shutting_down_in_state_record_before_restart(self, app: Application) -> None:
        """Whoever reads only the state file must tell a stalled process from a restarting one."""
        app.self_restarter(exit_process=lambda code: None)("소켓 오류 9건")
        assert app._shutting_down is True
        app.close()


class TestFailedItemReregistrationLimitConnection:
    """Do intake and worker actually receive the retry limit?

    A place to receive the limit is not the same as the assembly passing it. Without it a request
    that keeps failing revives on every redelivery.
    """

    def test_intake_receives_the_configured_upper_bound(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"job_max_attempts": 5})
        application = Application(profile, client)
        assert application.ingress()._job_max_attempts == 5
        application.close()


class TestFinishedJobCleanupConnection:
    """Is there a path that deletes finished jobs?

    `purge_finished()` exists, but with no caller the jobs table keeps growing. The retention must
    exceed the catchup window: shorter, and catchup takes an already answered message for an
    unanswered one and re-registers it, so the same answer goes out twice.
    """

    def test_a_cleanup_periodic_executor_is_built(self, app: Application) -> None:
        runner = app.job_purge_runner()
        assert runner.thread is None
        app.close()

    def test_one_round_actually_deletes(self, tmp_path: Path, client: FakeSlackClient) -> None:
        app = Application(write_profile(tmp_path, settings={"job_retention_sec": 0}), client)
        queue = app.queue()
        queue.enqueue(RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="x"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=True, lease=job.lease)
        app.job_purge_runner()._task()
        assert queue.counts() == {}
        app.close()

    def test_recently_finished_ones_are_not_deleted(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"job_retention_sec": 86400})
        application = Application(profile, client)
        queue = application.queue()
        queue.enqueue(RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="x"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=True, lease=job.lease)
        application.job_purge_runner()._task()
        assert queue.counts() != {}
        application.close()

    def test_the_retention_period_is_longer_than_the_catchup_max_window(self, app: Application) -> None:
        """Shorter, and catchup takes an already answered message as unanswered and re-registers."""
        assert app.settings.job_retention_sec > app.settings.catchup_max_window_sec
        app.close()


class TestFallbackEngineConnection:
    """Does the fallback run on the real request path?

    Building `FallbackEngine` and having a request pass its `run()` are different. Passing the raw
    runner to the pipeline defeats the wrapper, so quota exhaustion triggers no switch to the
    secondary engine and no state record.
    """

    @staticmethod
    def _profile_with_fallback(tmp_path: Path) -> Profile:
        # A different path from the primary, or the command alone cannot tell which engine ran.
        binary = tmp_path / "bin" / "fake-codex"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        return write_profile(
            tmp_path,
            fallback_engine={"type": "codex", "binary": str(binary), "model": "model-b"},
        )

    def test_without_a_fallback_direct_execution_is_used(self, app: Application) -> None:
        assert isinstance(app.engine_invoker, DirectInvoker)
        app.close()

    def test_with_a_fallback_it_goes_through_the_switch_verdict(self, tmp_path: Path, client: FakeSlackClient) -> None:
        application = Application(self._profile_with_fallback(tmp_path), client)
        assert isinstance(application.engine_invoker, FallbackInvoker)
        application.close()

    def test_pipeline_receives_that_component(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """Building it and connecting it to the request path are different things."""
        application = Application(self._profile_with_fallback(tmp_path), client)
        assert application.pipeline()._invoker is application.engine_invoker
        application.close()

    def test_watch_check_also_uses_the_same_part(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """If the check run calls the runner directly, no switch happens on that path."""
        import inspect

        from slack_cli_agent.core.wiring.watch import WatchWiring

        body = inspect.getsource(WatchWiring.run_check)
        assert "engine_runner.run(" not in body
        assert "engine_invoker.invoke(" in body

    def test_learning_batch_also_uses_the_same_parts(self, app: Application) -> None:
        """Passing a raw runner or a new DirectInvoker here leaves only the learning path outside
        the fallback.
        """
        analyzer = app.learning_batch()._builder._analyzer
        assert isinstance(analyzer, ProposalAnalyzer)
        assert analyzer._invoker is app.engine_invoker

    def test_learning_schedule_can_see_incomplete_dates(self, app: Application) -> None:
        """Without it, a day left incomplete by quota exhaustion drops out of candidates."""
        schedule = app.learning_schedule()
        assert cast(Any, schedule._unsettled_days).__self__ is app._learning_progress_store()

    def test_learning_schedule_can_see_whether_in_standby(self, app: Application) -> None:
        """Without it, old incomplete days get no ordering while today is in retry backoff."""
        schedule = app.learning_schedule()
        assert cast(Any, schedule._is_waiting).__self__ is app._learning_progress_store()

    def test_learning_batch_receives_the_analysis_gate_and_the_carryover_repository(self, app: Application) -> None:
        """Without it the analysis gate stays off and every channel is analysed every day."""
        batch = app.learning_batch()
        assert batch._gate is not None
        assert batch._carry is not None
        # Not under the proposal directory: ProposalStore.latest() scans that one.
        assert batch._carry._path.parent == app._learning_progress_store().directory
        assert batch._carry._path.parent != app.profile.paths.proposals

    def test_carryover_upper_bound_config_out_of_scope_returns_to_default_value(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Zero days makes gate construction raise, and the worker cannot start."""
        application = Application(write_profile(tmp_path, settings={"learning_max_defer_days": 0}), client)
        policy = application._learning_gate_policy()
        assert policy.max_defer_days == RuntimeSettings().learning_max_defer_days
        assert policy.min_entries == RuntimeSettings().learning_min_entries

    def test_learning_batch_receives_the_progress_state_repository(self, app: Application) -> None:
        """Without the progress store no per-channel retry runs and the batch analyses from
        scratch every time.
        """
        from slack_cli_agent.learning.progress import ProgressStore

        progress = app.learning_batch()._progress
        assert isinstance(progress, ProgressStore)
        assert progress._dir == app._profile.paths.proposals / "progress"

    def test_engine_picks_and_sends_blank_when_the_learning_model_is_not_set(self, app: Application) -> None:
        """A shared string is not a valid model name on codex or gemini profiles; sending it
        empty lets the runner fill in that engine's spec.model.
        """
        analyzer = app.learning_batch()._builder._analyzer
        assert isinstance(analyzer, ProposalAnalyzer)
        assert analyzer._model is None

    def test_goes_through_as_is_when_the_learning_model_is_set(self, tmp_path: Path, client: FakeSlackClient) -> None:
        from dataclasses import replace
        application = Application(self._profile_with_fallback(tmp_path), client)
        application._settings = replace(application._settings, learning_model="정한모델")
        analyzer = application.learning_batch()._builder._analyzer
        assert isinstance(analyzer, ProposalAnalyzer)
        assert analyzer._model == "정한모델"
        application.close()

    def test_same_part_is_reused_repeatedly(self, app: Application) -> None:
        assert app.engine_invoker is app.engine_invoker
        app.close()

    def test_the_review_reaction_path_also_uses_the_same_part(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Postmortem, debug trace and format review must not call the runner directly.

        Otherwise an owner review on an exhausted primary engine records no switch and keeps
        calling the primary.
        """
        application = Application(self._profile_with_fallback(tmp_path), client)
        for task in application.review_tasks().values():
            assert task._engine._invoker is application.engine_invoker
        application.close()

    def test_the_review_path_receives_the_slot_to_read(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Without path guidance the review runs not knowing which places it may read."""
        application = Application(self._profile_with_fallback(tmp_path), client)
        for task in application.review_tasks().values():
            # The source repo root is readable so a postmortem can open its own code.
            from slack_cli_agent.core.wiring.review import CODE_ROOT
            assert task._engine._readable_dirs == (*application.readable_dirs, CODE_ROOT)
            assert (CODE_ROOT / "src" / "slack_cli_agent").is_dir()
        application.close()

    def test_the_three_review_categories_receive_the_persona_and_per_category_guideline_as_system_guideline(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """The review prompt says to follow the postmortem format given in the system prompt.

        With empty system instructions the engine gets no format to follow, no do-not-modify
        rules and no bot persona.
        """
        from slack_cli_agent.engine.base import EngineRequest, EngineResponse

        profile.paths.persona.mkdir(parents=True, exist_ok=True)
        (profile.paths.persona / "PERSONA.md").write_text("시험봇 페르소나 원문", encoding="utf-8")
        application = Application(profile, client)
        guideline = {
            "dango": "현재 작업은 사후 분석이다",
            "brain": "현재 단계는 디버그 프로세스다",
            "pencil2": "현재 단계는 서식 점검이다",
        }
        class recorder:
            def __init__(self) -> None:
                self.received: list[EngineRequest] = []

            def invoke(self, request: EngineRequest, origin: Any = None) -> EngineResponse:
                self.received.append(request)
                return EngineResponse(
                    ok=True, body="", session_id="s", model_actual=None,
                    elapsed=0.0, turns=None, usage=None,
                )

        for emoji, task in application.review_tasks().items():
            record = recorder()
            task._engine._invoker = record
            task._engine.run("점검", None, False)
            system = record.received[0].system_prompt
            assert "시험봇 페르소나 원문" in system, emoji
            assert guideline[emoji] in system, emoji
            for other_emoji, other_guideline in guideline.items():
                if other_emoji != emoji:
                    assert other_guideline not in system, (emoji, other_emoji)
        application.close()

    @staticmethod
    def _check_system_prompt(application: Application, prompt: str) -> dict[str, str]:
        from slack_cli_agent.engine.base import EngineRequest, EngineResponse

        class recorder:
            def __init__(self) -> None:
                self.received: list[EngineRequest] = []

            def invoke(self, request: EngineRequest, origin: Any = None) -> EngineResponse:
                self.received.append(request)
                return EngineResponse(
                    ok=True, body="", session_id="s", model_actual=None,
                    elapsed=0.0, turns=None, usage=None,
                )

        result: dict[str, str] = {}
        for emoji, task in application.review_tasks().items():
            record = recorder()
            task._engine._invoker = record
            task._engine.run(prompt, None, False)
            result[emoji] = record.received[0].system_prompt
        return result

    def test_the_review_system_guideline_has_no_conversation_coordinates_line(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """A review turn has no thread_ts, so an empty "thread_ts=" coordinate would make the
        engine upload files to the channel top level instead of the review thread."""
        application = Application(profile, client)
        for emoji, system in self._check_system_prompt(application, "점검").items():
            assert "이 대화의 좌표" not in system, emoji
        application.close()

    def test_the_review_system_guideline_loads_topic_knowledge_with_the_review_prompt(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """Topic knowledge is chosen from the words of the review prompt, so composing with an
        empty prompt drops the knowledge for the conversation's topic."""
        profile.paths.knowledge.mkdir(parents=True, exist_ok=True)
        (profile.paths.knowledge / "_airflow.md").write_text(
            "<!-- when: 에어플로우 -->\n에어플로우 주제 지식 원문", encoding="utf-8"
        )
        application = Application(profile, client)
        for emoji, system in self._check_system_prompt(
            application, "대화 원문 : 에어플로우 DAG 가 실패했다"
        ).items():
            assert "에어플로우 주제 지식 원문" in system, emoji
        application.close()

    def test_the_review_system_guideline_loads_domain_files_by_the_same_rule_as_the_usual_path(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory,
        client: FakeSlackClient,
    ) -> None:
        """An ordinary owner turn loads domain files when the channel workdir is a repo outside
        home (pipeline._domain_applies); a postmortem of that conversation must see it too."""
        domain = tmp_path / "DOMAIN.md"
        domain.write_text("사내 도메인 사실 원문", encoding="utf-8")
        profile = write_profile(tmp_path, domain_file=str(domain))
        # The home is isolated to tmp_path, so the repo must sit outside it.
        repo = tmp_path_factory.mktemp("repo")
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"C_TROUBLE": {"name": "트러블", "workdir": str(repo)}}),
            encoding="utf-8",
        )
        application = Application(profile, client)
        for emoji, system in self._check_system_prompt(application, "점검").items():
            assert "사내 도메인 사실 원문" in system, emoji
        application.close()


    def test_whole_assembly_continues_from_limit_exhaustion_to_secondary_execution(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Only the two real engines built from the profile, plus the state file, show that quota
        exhaustion is recorded as a switch and that the next approved request goes out on the
        secondary binary.
        """
        import subprocess

        from slack_cli_agent.engine.base import EngineRequest
        from slack_cli_agent.engine.switcher import EngineSwitcher

        profile = self._profile_with_fallback(tmp_path)
        assert profile.fallback_engine is not None
        primary = str(profile.primary_engine.binary)
        secondary = str(profile.fallback_engine.binary)
        application = Application(profile, client)
        engine = application.engine
        executed_command: list[list[str]] = []

        def stub(cmd: list[str], cwd: str, timeout: float, env: Any = None) -> Any:
            executed_command.append(cmd)
            if cmd[0] == primary:
                # The claude CLI reports quota exhaustion with exit code 1 and JSON on stdout.
                body = json.dumps({"result": "5-hour limit reached", "api_error_status": 429})
                return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=body, stderr="")
            body = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "th-1"}),
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "text": "2차 답변"},
                        }
                    ),
                ]
            )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=body, stderr="")

        engine.runner._run = stub  # type: ignore[attr-defined]
        request = EngineRequest(
            prompt="질문", system_prompt="", session_id=None, resume=False,
            model=None, effort="low", workdir=tmp_path,
        )

        application.engine_invoker.invoke(request)

        switcher = EngineSwitcher(profile.paths.engine_state)
        assert switcher.is_switched()

        switcher.approve()
        executed_command.clear()
        response = application.engine_invoker.invoke(request)

        assert response.body == "2차 답변"
        assert [cmd[0] for cmd in executed_command] == [secondary]
        application.close()


class TestLearningAccumulationSlotConnection:
    """Files people write and files learning accumulates live in separate places.

    Passing the old path keeps the writes going to the human place, and a loader that does not get
    the learning path drops what was accumulated from the prompt.
    """

    def test_learning_application_writes_to_the_learning_slot(self, app: Application) -> None:
        assert app.learning_batch()._applier._dir == app.profile.paths.learned

    def test_prompt_assembly_also_reads_the_learning_slot(self, app: Application) -> None:
        composer = app._composer()
        assert isinstance(composer, SystemPromptComposer)
        assert composer._knowledge._learned_dir == app.profile.paths.learned


class TestAgentPanelConnection:
    """Building the panel and having intake receive its events are different things."""

    def test_intake_receives_the_panel(self, app: Application) -> None:
        assert app.ingress()._assistant is not None

    def test_uses_the_profile_guidance_phrase(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, agent_greeting="신지입니다. 무엇을 도와드릴까요?")
        application = Application(profile, client)
        assistant = application.ingress()._assistant
        assert assistant is not None
        assert assistant._greeting == "신지입니다. 무엇을 도와드릴까요?"
        application.close()

    def test_absent_guidance_phrase_uses_default_phrase(self, app: Application) -> None:
        from slack_cli_agent.slack.assistant import DEFAULT_GREETING

        assistant = app.ingress()._assistant
        assert assistant is not None
        assert assistant._greeting == DEFAULT_GREETING

    def test_uses_the_profile_proposal_prompt(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(
            tmp_path, agent_prompts=[{"title": "오늘 할 일", "message": "오늘 할 일을 알려줘"}],
        )
        application = Application(profile, client)
        assistant = application.ingress()._assistant
        assert assistant is not None
        prompts = assistant._prompts
        assert [p.title for p in prompts] == ["오늘 할 일"]
        application.close()


class TestSocketMetricSourceConnection:
    """The snapshot is written by the worker while the socket exists only in intake.

    Without this link intake's reconnect counts never reach the worker-written state.json.
    """

    def test_error_count_is_emitted_as_unmeasured_instead_of_0(self, app: Application) -> None:
        snapshot = app._snapshot_source()
        assert snapshot.socket_error_timestamps() is None

    def test_reconnection_reads_from_ledger_written_by_intake_handler(self, app: Application) -> None:
        epochs = app.connection_epochs()
        epochs.record_connection(ConnectionKind.INITIAL)
        epochs.record_connection(ConnectionKind.RECONNECT)
        assert len(app._snapshot_source().socket_reconnect_timestamps()) == 1


class TestPluginEngineRegistration:
    """Does an engine added by a plugin actually enter the assembly?

    A contract the assembly never calls leaves that engine unused on every execution path.
    """

    @staticmethod
    def plugin_adding_engine() -> BotPlugin:
        from slack_cli_agent.engine.base import Engine

        class others_engine(Engine):
            name = "mine"

            def build_command(self, request: Any) -> list[str]:
                return ["true"]

            def parse(self, stdout: str, stderr: str, returncode: int) -> Any:
                raise NotImplementedError

        class engine_plugin(BotPlugin):
            name = "engine-plugin"

            def engines(self) -> Sequence[type[Engine]]:
                return (others_engine,)

        return engine_plugin()

    def test_can_use_an_engine_the_plugin_added(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path)
        application = Application(profile, client, plugins=[self.plugin_adding_engine()])
        assert "mine" in application.engine_registry.available()

    def test_only_the_default_engine_exists_without_a_plugin(self, profile: Profile, client: FakeSlackClient) -> None:
        assert Application(profile, client).engine_registry.available() == ["claude", "codex", "gemini"]

    def test_it_is_also_added_to_the_injected_registry(self, tmp_path: Path, client: FakeSlackClient) -> None:
        """Only an externally injected registry would hide a missing plugin engine."""
        from slack_cli_agent.engine.registry import EngineRegistry

        profile = write_profile(tmp_path)
        application = Application(
            profile, client, plugins=[self.plugin_adding_engine()], engine_registry=EngineRegistry()
        )
        assert application.engine_registry.available() == ["mine"]


class TestResponseRecord:
    """Is the writer of the material the learning batch reads really in the assembly?

    A part outside the pipeline writes not one line, and the batch then ends every day with
    "no response records".
    """

    def test_response_record_goes_into_pipeline(self, app: Application) -> None:
        assert app.pipeline()._response_archive is app.response_archive()

    def test_returns_the_same_object(self, app: Application) -> None:
        assert app.response_archive() is app.response_archive()

    def test_leaves_under_state_directory(self, app: Application) -> None:
        assert app.response_archive()._root == app.profile.paths.responses

    def test_sets_the_date_in_kst(self, app: Application) -> None:
        """On UTC, late evening records would land in the next day's file."""
        assert app.response_archive()._clock().utcoffset() == timedelta(hours=9)


class TestLearningBatch:
    """Is the batch that creates proposals connected to the assembly and the worker?

    Without that entry point the show, apply and revert commands stay alive while nobody creates
    the proposal files they read.
    """

    def test_returns_the_same_object(self, app: Application) -> None:
        assert app.learning_batch() is app.learning_batch()

    def test_reads_response_record(self, app: Application) -> None:
        assert app.learning_batch()._archives is app.response_archive()

    def test_notifies_admin_channel(self, app: Application) -> None:
        assert app.learning_batch()._notify == app._notify_admin

    def test_a_send_failure_is_returned_as_false(self, app: Application) -> None:
        """Storing in the hold queue is not the same as reaching a person; one value for both
        would read an immediate send failure as a success."""
        def failure(*args: object, **kwargs: object) -> str:
            raise RuntimeError("슬랙 발송 실패")

        app.publisher().post = failure  # type: ignore[method-assign]
        assert app._notify_owner("본문") is False
        saved = json.loads(app.pending_report()._path.read_text(encoding="utf-8"))
        assert saved["text"] == "본문"

    def test_a_send_success_is_returned_as_true(self, app: Application) -> None:
        assert app._notify_owner("본문") is True

    def test_executor_name_is_learning_batch(self, app: Application) -> None:
        assert app.learning_batch_runner().name == "learning_batch"

    def test_day_is_seen_as_finished_only_with_done_marker(self, app: Application) -> None:
        """Judging by proposal file existence makes a day whose apply failed never run again."""
        proposals = app.profile.paths.proposals
        proposals.mkdir(parents=True, exist_ok=True)
        (proposals / "2026-09-14.json").write_text("{}", encoding="utf-8")
        assert app._learning_day_done("2026-09-14") is False

        (proposals / "2026-09-14.done").write_text("{}", encoding="utf-8")
        assert app._learning_day_done("2026-09-14") is True

    def test_does_not_run_batch_if_no_dates_to_analyze(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """The periodic runner ticks often. Without the verdict every tick re-analyses that day's
        records, calls the engine and overwrites the proposal file."""
        application = Application(write_profile(tmp_path, settings={"learning_run_hour": 23}), client)
        batch = RecordingBatch()
        application._learning_batch = batch  # type: ignore[assignment]  # only whether it is called
        proposals = application.profile.paths.proposals
        proposals.mkdir(parents=True, exist_ok=True)
        for moment in (datetime.now(KST), datetime.now(KST) - timedelta(days=1)):
            (proposals / f"{moment.strftime('%Y-%m-%d')}.done").write_text("{}", encoding="utf-8")

        application._learning_batch_tick()

        assert batch.days == []

    def test_baseline_time_config_out_of_scope_falls_back_to_default(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """Outside 0-23 the batch never runs on any day, so a config typo stops it."""
        application = Application(write_profile(tmp_path, settings={"learning_run_hour": 25}), client)
        assert application.learning_schedule()._run_hour == RuntimeSettings().learning_run_hour

    def test_runs_batch_with_dates_if_dates_to_analyze_exist(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        application = Application(write_profile(tmp_path, settings={"learning_run_hour": 0}), client)
        batch = RecordingBatch()
        application._learning_batch = batch  # type: ignore[assignment]  # only the call arguments

        application._learning_batch_tick()

        assert batch.days == [datetime.now(KST).strftime("%Y-%m-%d")]


class RecordingBatch:
    """Records learning batch calls only, to observe whether the runner verdict calls it."""

    def __init__(self) -> None:
        self.days: list[str] = []

    def run(self, day: str | None = None) -> BatchReport:
        self.days.append(day or "")
        return BatchReport(day=day or "", ran=False, reason="시험용", proposal=None)


class TestPublisherAuditRecordWiring:
    """MessagePublisher takes an audit argument, and the assembly must pass it; otherwise split
    and post failures leave no record at all."""

    def test_post_failure_stays_in_audit_record(self, tmp_path: Path) -> None:
        from slack_cli_agent.core.errors import SlackError

        class FailingClient(FakeSlackClient):
            def __getattr__(self, name: str) -> Any:
                if name == "chat_postMessage":
                    def fail(**kwargs: Any) -> dict[str, Any]:
                        raise RuntimeError("슬랙 게시 실패")
                    return fail
                return super().__getattr__(name)

        profile = write_profile(tmp_path)
        app = Application(profile, FailingClient())
        with pytest.raises(SlackError):
            app.publisher().post("C1", "1.1", "본문", rich=False)

        lines = profile.paths.audit_log.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["kind"] for line in lines] == ["post_failed"]

    def test_audit_record_is_the_same_instance_as_the_pipeline(self, tmp_path: Path) -> None:
        """Separate instances split the jsonl handle and the clock, so one span lands twice."""
        app = Application(write_profile(tmp_path), FakeSlackClient())
        assert app.pipeline().audit is app.audit()


class TestGatewayProfileWiring:
    """The startup log must name the profile to tell which bot connected when several run.
    SlackGateway takes profile_name and the assembly has to pass it."""

    def test_gateway_receives_profile_name(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path, name="어느봇")
        app = Application(profile, FakeSlackClient())

        assert app.gateway()._profile_name == "어느봇"


class TestOwnerDmPath:
    """An unset owner_dm posts to an empty channel and fails with channel_not_found, and the hold
    report repeats that failure on every tick. The owner user id is known, so open a DM and use
    that."""

    def test_without_owner_dm_opens_a_dm_with_the_owner(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        client.open_channel = "D_OPENED"
        app = Application(write_profile(tmp_path), client=client)

        app._post_owner_dm("본문")

        opened = [kw for name, kw in client.calls if name == "conversations_open"]
        assert opened and opened[0]["users"] == "U_OWNER"
        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert posted and posted[0]["channel"] == "D_OPENED"

    def test_uses_owner_dm_as_is_when_the_profile_specifies_one(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(write_profile(tmp_path, owner_dm="D_FIXED"), client=client)

        app._post_owner_dm("본문")

        assert not [name for name, _ in client.calls if name == "conversations_open"]
        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert posted and posted[0]["channel"] == "D_FIXED"

    def test_does_not_reopen_a_dm_once_opened(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        client.open_channel = "D_OPENED"
        app = Application(write_profile(tmp_path), client=client)

        app._post_owner_dm("첫 번째")
        app._post_owner_dm("두 번째")

        assert len([name for name, _ in client.calls if name == "conversations_open"]) == 1


class TestWatchCheckTurnAssemblyContext:
    """A check turn only reads. Giving it the general watch guidance would lead that turn to start
    new work.
    """

    def test_passes_watch_check_as_true(self, tmp_path: Path, monkeypatch: Any) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assembly = _prompt_assembly_stub()
        app._composer = lambda: assembly  # type: ignore[method-assign]
        monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: None)

        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), WatchOutcome.UNKNOWN)

        assert assembly.received_context and assembly.received_context[0].watch_check is True

    def test_watch_check_turn_also_uses_one_slug_for_dm(self, tmp_path: Path, monkeypatch: Any) -> None:
        """This path computed its own slug, so fixing the pipeline alone leaves the watch turn
        selecting different knowledge."""
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchjobs import WatchJob

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assembly = _prompt_assembly_stub()
        app._composer = lambda: assembly  # type: ignore[method-assign]
        monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: None)

        app._watch_run_check(WatchJob(
            id=1, channel="D0AAA", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), WatchOutcome.UNKNOWN)

        assert assembly.received_context[0].channel_slug == "dm"

    def test_usual_path_is_false(self, tmp_path: Path) -> None:
        """A default of true gives every turn the check-turn guidance so nobody can register a
        watch; looking only at the check turn misses that inversion."""
        from slack_cli_agent.prompt.sections import CompositionContext

        assert CompositionContext(principal=_owner()).watch_check is False


class TestWatchCheckTurnRunnerSlot:
    """A check turn runs long after registration. Its result file sits under the workdir of the
    registration, so recomputing from current channel settings looks at a different place.
    """

    def _captures_request(self, tmp_path: Path, monkeypatch: Any, job: Any) -> Any:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        captured_request: list[Any] = []

        def record(self: Any, engine: Any, request: Any) -> None:
            captured_request.append(request)

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        monkeypatch.setattr(EngineRunner, "run", record)
        app._watch_run_check(job, WatchOutcome.UNKNOWN)
        return captured_request[0]

    def _job(self, **overrides: Any) -> Any:
        from slack_cli_agent.reliability.watchjobs import WatchJob

        base: dict[str, Any] = {
            "id": 1, "channel": "C1", "thread_ts": "1.1", "condition": "배포 확인",
            "created_at": 0.0, "last_run": None,
        }
        base.update(overrides)
        return WatchJob(**base)

    def test_uses_the_registration_time_slot_as_is(self, tmp_path: Path, monkeypatch: Any) -> None:
        slot = tmp_path.parent / f"{tmp_path.name}-watch"
        slot.mkdir(exist_ok=True)
        request = self._captures_request(
            tmp_path, monkeypatch, self._job(workdir=str(slot))
        )

        assert request.workdir == slot

    def test_without_a_registration_time_slot_the_default_value_is_used(self, tmp_path: Path, monkeypatch: Any) -> None:
        """Rows registered before this column existed have an empty value; running with an empty
        path lets the engine run anywhere."""
        request = self._captures_request(tmp_path, monkeypatch, self._job())

        assert str(request.workdir) not in ("", ".")


class TestWatchDuplicateVerdictTurnTools:
    """The dedup turn gets the conversation and the draft as a prompt and answers with one tag.

    `from_names([])` is unlimited rather than forbidden, so this turn received every tool, and a
    non-owner watch put foreign input into a turn with write, network and auto-approval open.
    """

    def test_a_duplicate_verdict_turn_blocks_all_tools(self, tmp_path: Path, monkeypatch: Any) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.engine.tool_selection import ToolAccess
        from slack_cli_agent.reliability.watchjobs import WatchJob

        captured_request: list[Any] = []

        def record(self: Any, engine: Any, request: Any) -> None:
            captured_request.append(request)

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        monkeypatch.setattr(EngineRunner, "run", record)
        app._run_watch_supersede_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.GENERAL,
        ), "대화 내용", "완료 보고 초안")

        assert captured_request and captured_request[0].tools.access is ToolAccess.FORBIDDEN
        assert captured_request[0].tools.can_act is False


class TestWatchCheckerWiring:
    """A changed check-callback signature that the assembly does not follow passes every unit test
    and dies only in production.
    """

    def test_judge_is_injected(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchResultReader

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())

        assert isinstance(app.watch_checker()._results, WatchResultReader)

    def test_confirmation_callback_receives_the_verdict_result(self, tmp_path: Path, monkeypatch: Any) -> None:
        """Calls the assembled callback exactly the way the checker calls it."""
        from slack_cli_agent.reliability.watchjobs import WatchJob
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        captured_prompt: list[str] = []
        monkeypatch.setattr(
            EngineRunner, "run",
            lambda self, engine, request: captured_prompt.append(request.prompt),
        )
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        job = WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, workdir=str(tmp_path), run_id="r1",
        )

        app.watch_checker()._run_check(job, WatchOutcome.FAILED)

        assert captured_prompt and "실패로 끝났다" in captured_prompt[0]


def _owner() -> Any:
    from slack_cli_agent.auth.principal import Principal, TrustLevel

    return Principal(user_id="U1", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True)


class TestProgressDisplayAuditRecordWiring:
    """ProgressCoordinator takes an audit argument; if the assembly does not pass it, a tool name
    missing from the table is recorded nowhere."""

    def test_tool_names_not_in_the_table_are_left_in_the_audit_record(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        # Reuse the mapper the coordinator holds; running a session would depend on thread times.
        assert app.progress()._mapper.label_for("새로생긴도구") == "확인하는 중"
        lines = profile.paths.audit_log.read_text(encoding="utf-8").splitlines()
        record = [json.loads(line) for line in lines]
        assert [x["kind"] for x in record] == ["progress_unknown_tool"]
        assert record[0]["tool"] == "새로생긴도구"


class TestBotMentionGuardConnection:
    """Is the guard that strips other bots' mentions in the assembly?

    Built but left out of the pipeline, a `<@U...>` in the answer wakes that bot, and its answer
    wakes this one back, on and on.
    """

    def test_guards_enter_the_pipeline(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.mentions import BotMentionGuard

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        assert any(isinstance(g, BotMentionGuard) for g in app._guards()._guards)

    def test_bot_mention_is_actually_removed(self, tmp_path: Path) -> None:
        client = FakeSlackClient()
        client.users_info = lambda **kw: {  # type: ignore[method-assign]
            "user": {"id": kw.get("user"), "is_bot": True, "profile": {"real_name": "레이"}}
        }
        app = Application.from_profile(write_profile(tmp_path), client=client)

        result = app._guards().run("자세한 것은 <@U0REI> 에게 물어보세요", GuardContext())

        assert "<@U0REI>" not in result.body
        assert "레이" in result.body

    def test_human_mention_becomes_name(self, tmp_path: Path) -> None:
        client = FakeSlackClient()
        client.users_info = lambda **kw: {  # type: ignore[method-assign]
            "user": {"id": kw.get("user"), "is_bot": False, "profile": {"real_name": "홍길동"}}
        }
        app = Application.from_profile(write_profile(tmp_path), client=client)

        result = app._guards().run("확인은 <@U0TAEL> 께 부탁드립니다", GuardContext())

        assert "<@U0TAEL>" not in result.body
        assert "홍길동" in result.body


class TestChitchatChannelBotMention:
    """A mention must survive when a person asks for another bot to be called.

    A small-talk channel keeps the mention only for bots this request named by `<@ID>` or display
    name. Bots that were not asked for, and the asked bot itself, become plain names, which stops
    three or more bots from waking each other in a loop. A work channel still converts to names
    when bot_mentions is unset.
    """

    _NAMES: ClassVar[dict[str, str]] = {"U0GUCHI": "구치파치", "U0DEAG": "데이전트"}

    def _app(self, tmp_path: Path, config: dict[str, Any]) -> Application:
        client = FakeSlackClient()
        client.users_info = lambda **kw: {  # type: ignore[method-assign]
            "user": {
                "id": kw.get("user"), "is_bot": True,
                "profile": {"real_name": self._NAMES.get(kw.get("user") or "", "레이")},
            }
        }
        profile = write_profile(tmp_path)
        ChannelRegistry(profile.paths.channels).update("C_CHAT", config)
        return Application.from_profile(profile, client=client)

    def test_chat_channel_keeps_bot_call_requested_by_id(self, tmp_path: Path) -> None:
        app = self._app(tmp_path, {"mode": "chat"})
        ctx = GuardContext(channel="C_CHAT", asker_id="U0HUMAN", request_text="<@U0GUCHI> 불러 줘")
        result = app._guards().run("<@U0GUCHI> 신영철님이 찾으셔", ctx)
        assert result.body.startswith("<@U0GUCHI>")

    def test_chat_channel_keeps_bot_call_requested_by_name(self, tmp_path: Path) -> None:
        app = self._app(tmp_path, {"chat": "active"})
        ctx = GuardContext(channel="C_CHAT", asker_id="U0HUMAN", request_text="구치파치 불러 줘")
        result = app._guards().run("<@U0GUCHI> 신영철님이 찾으셔", ctx)
        assert result.body.startswith("<@U0GUCHI>")

    def test_chat_channel_also_replaces_bot_not_requested_with_name(self, tmp_path: Path) -> None:
        app = self._app(tmp_path, {"mode": "chat"})
        ctx = GuardContext(channel="C_CHAT", asker_id="U0HUMAN", request_text="구치파치 불러 줘")
        result = app._guards().run("<@U0GUCHI> 와 <@U0DEAG> 둘 다 봐 줘", ctx)
        assert "<@U0GUCHI>" in result.body
        assert "<@U0DEAG>" not in result.body
        assert "데이전트" in result.body

    def test_chat_channel_does_not_recall_bot_that_was_asked(self, tmp_path: Path) -> None:
        app = self._app(tmp_path, {"chat": "active"})
        ctx = GuardContext(
            channel="C_CHAT", asker_id="U0GUCHI", request_text="<@U0GUCHI> 가 묻는다 구치파치",
        )
        result = app._guards().run("<@U0GUCHI> 알았어", ctx)
        assert "<@U0GUCHI>" not in result.body

    def test_work_channel_converts_to_name_even_when_requested(self, tmp_path: Path) -> None:
        app = self._app(tmp_path, {"mode": "private"})
        ctx = GuardContext(channel="C_CHAT", asker_id="U0HUMAN", request_text="<@U0GUCHI> 불러 줘")
        result = app._guards().run("<@U0GUCHI> 확인 부탁", ctx)
        assert "<@U0GUCHI>" not in result.body


class TestRecipientGuardExceptionAssembly:
    """Do the leading-mention exceptions (paired bot, bot account, mention in the request body)
    hold in the assembly too?
    """

    def test_person_called_by_request_stays_at_head_and_has_no_guidance_text(self, tmp_path: Path) -> None:
        client = FakeSlackClient()
        client.users_info = lambda **kw: {  # type: ignore[method-assign]
            "user": {"id": kw.get("user"), "is_bot": False, "profile": {"real_name": "홍길동"}}
        }
        app = Application.from_profile(write_profile(tmp_path), client=client)
        ctx = GuardContext(asker_id="U0ASK", request_text="<@U0NEW> 님께 인사해 줘")

        result = app._guards().run("<@U0NEW> 님 반갑습니다", ctx)

        assert result.body == "홍길동 님 반갑습니다"

    def test_wrong_person_is_deleted_but_no_guidance_text_attached(self, tmp_path: Path) -> None:
        client = FakeSlackClient()
        client.users_info = lambda **kw: {  # type: ignore[method-assign]
            "user": {"id": kw.get("user"), "is_bot": False, "profile": {"real_name": "홍길동"}}
        }
        app = Application.from_profile(write_profile(tmp_path), client=client)

        result = app._guards().run("<@U0ELSE> 님 확인했습니다", GuardContext(asker_id="U0ASK"))

        assert result.body == "확인했습니다"

    def test_a_failed_partner_bot_lookup_becomes_a_name_in_channels_without_bot_mention_allowance(
        self, tmp_path: Path,
    ) -> None:
        """The paired-bot exception must not skip BotMentionGuard's channel verdict. Reading the
        paired bot as a person would let a mention survive in a channel without bot_mentions and
        open a loop of waking each other."""
        client = FakeSlackClient()

        def broken(**_kw: Any) -> dict[str, Any]:
            raise RuntimeError("users_info 실패")

        client.users_info = broken  # type: ignore[method-assign]
        app = Application.from_profile(
            write_profile(tmp_path, controller_user_ids=["U0PEER"]), client=client,
        )

        result = app._guards().run("<@U0PEER> 이 건 같이 봐 주세요", GuardContext(asker_id="U0ASK"))

        assert "<@U0PEER>" not in result.body
        assert "첫머리를 지웠" not in result.body

    def test_the_partner_bot_is_judged_a_bot_even_if_the_lookup_fails(self, tmp_path: Path) -> None:
        client = FakeSlackClient()

        def broken(**_kw: Any) -> dict[str, Any]:
            raise RuntimeError("users_info 실패")

        client.users_info = broken  # type: ignore[method-assign]
        app = Application.from_profile(
            write_profile(tmp_path, controller_user_ids=["U0PEER"]), client=client,
        )

        assert app._is_bot_or_peer("U0PEER") is True
        assert app._is_bot_or_peer("U0HUMAN") is False


class TestCheckSlowReportConnection:
    """Is slow-run reporting attached to the review path too?

    Without it a review that stretches close to its timeout leaves one audit number and nothing else.
    """

    def test_a_reporter_is_injected_into_the_review(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        for task in app.review_tasks().values():
            assert task._slow_reporter is not None

    def test_a_separate_baseline_is_used_for_the_review(self, tmp_path: Path) -> None:
        """A review takes minutes by nature; sharing the request threshold means changing one
        drags the other along."""
        app = Application.from_profile(
            write_profile(tmp_path, settings={"review_slow_report_sec": 111, "slow_report_sec": 222}),
            client=FakeSlackClient(),
        )
        task = next(iter(app.review_tasks().values()))
        reporter = cast(Any, task._slow_reporter)
        assert reporter._settings.slow_report_sec == 111


class TestMentionNameWiredIntoAssembly:
    """Unit tests inject the resolver directly, so a missing injection still passes. The body keeps
    the original text while resolved names go in the header, so the header is what must receive
    the resolver."""

    def test_the_head_receives_the_user_group_resolver(self, app: Application) -> None:
        app._group_names._cache["S1"] = "데이터팀"  # type: ignore[attr-defined]
        head = app.pipeline()._transcript.tag_current(
            CurrentMessage(ts="1.0", user="U1", raw_text="<!subteam^S1> 봐줘", body="<!subteam^S1> 봐줘"),
        )
        assert "-> @데이터팀 그룹]" in head.splitlines()[0]

    def test_the_head_receives_the_name_resolver_and_the_body_is_the_original_text(self, app: Application) -> None:
        app._names._cache["U9"] = "홍길동"  # type: ignore[attr-defined]
        head = app.pipeline()._transcript.tag_current(
            CurrentMessage(ts="1.0", user="U1", raw_text="<@U9> 봐줘", body="<@U9> 봐줘"),
        )
        assert "-> 홍길동]" in head.splitlines()[0]
        assert head.splitlines()[-1] == "<@U9> 봐줘"


class TestOnlyOwnMentionRemovedFromIncomingBody:
    """Without this function the ingress keeps its old default and strips other people's mentions
    too. Unit tests inject a double directly and pass."""

    def test_someone_elses_mention_stays_in_the_queue(self, app: Application, client: FakeSlackClient) -> None:
        client.auth_test = lambda **kw: {  # type: ignore[method-assign]
            "ok": True, "user_id": "U_BOT", "bot_id": "B_BOT", "team_id": "T1",
        }
        # Intake access control filters out a third party in an unregistered channel.
        app._channels.register("C1", "테스트")
        app.ingress()._process(
            RequestContext(
                channel="C1", user="U9", ts="1.0", thread_ts="1.0",
                text="<@U_BOT> <@U9> 에게 물어봐",
            ),
            {},
        )
        job = app.queue().claim_next("시험")
        assert job is not None
        assert job.context.text == "<@U9> 에게 물어봐"


class TestEngineStateUsesPreflightVerdictAsIs:
    """Preflight, Application construction and the first request all happen in one process. If
    construction clears the read record, the deny baseline preflight took disappears in between,
    so a deleted file looks new and the first request runs with no deny."""

    def test_application_creation_does_not_erase_earlier_reading(
        self, profile: Profile, client: FakeSlackClient, tmp_path: Path
    ) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "settings.json"
        path.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        load_settings_file(path)  # the same call preflight makes at startup
        path.unlink()

        Application(profile, client)

        with pytest.raises(ConfigError):
            load_settings_file(path)


class TestReadScopeExcludesWholeAttachmentDirectory:
    """attach_dir holds every conversation's attachments under one root. Putting that value into
    readable_dirs lets one request's engine list the directory and see other conversations'
    attachments. The pipeline separately adds only the subfolder of the files each request
    actually received."""

    def test_attach_dir_itself_absent(self, tmp_path: Path, client: FakeSlackClient) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=client)
        assert app._profile.attach_dir not in app.readable_dirs
        app.close()


class TestNoDisplayPlaceholderAssembly:
    """The final instructions the application passes to the engine must hold no raw placeholder.

    Component tests inject placeholder values into PromptLibrary directly and pass. If the assembly
    does not pass them, `<<NEVER_DISCLOSE>>` stays raw in the general user instructions and the
    disclosure guard disappears entirely.
    """

    STRANGER = Principal(
        user_id="U_STRANGER", channel="C1", trust=TrustLevel.GENERAL,
        is_direct_message=False,
    )
    OWNER_DM = Principal(
        user_id="U_OWNER", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True,
    )

    def test_general_user_guideline_fills_disclosure_prohibition_guard(self, app: Application) -> None:
        text = app._composer().compose(
            CompositionContext(principal=self.STRANGER, channel_mode="chat"),
        )
        assert "<<NEVER_DISCLOSE>>" not in text
        guard = app._composer()._library.text("NEVER_DISCLOSE")
        assert guard.strip() and guard.strip() in text

    def test_prohibited_exposure_phrase_in_state_directory_takes_precedence(self, app: Application) -> None:
        prompts = app.profile.paths.prompts
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "never_disclose.md").write_text("운영자 노출금지 문구", encoding="utf-8")
        text = app._composer().compose(
            CompositionContext(principal=self.STRANGER, channel_mode="chat"),
        )
        assert "운영자 노출금지 문구" in text
        assert "<<NEVER_DISCLOSE>>" not in text

    def test_disclosure_prohibition_guard_is_dropped_in_top_permission_slot(self, app: Application) -> None:
        text = app._composer().compose(
            CompositionContext(principal=self.OWNER_DM, channel_mode="private"),
        )
        guard = app._composer()._library.text("NEVER_DISCLOSE")
        assert "<<NEVER_DISCLOSE>>" not in text
        assert guard.strip() not in text

    def test_airflow_guidance_filled_with_profile_control_tool_path(
        self, tmp_path: Path, client: FakeSlackClient,
    ) -> None:
        profile = write_profile(
            tmp_path, airflow_ctl="~/bin/airflow_ctl.sh",
            plugins=["slack_cli_agent.plugin.airflow"],
        )
        prompts = profile.paths.prompts
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "airflow_note.md").write_text(
            "제어 도구 : <<AIRFLOW_CTL>> <명령>", encoding="utf-8",
        )
        application = Application(profile, client)
        text = application._composer().compose(CompositionContext(
            principal=self.STRANGER, channel_mode="chat", airflow_admin=True,
        ))
        assert "<<AIRFLOW_CTL>>" not in text
        assert f"제어 도구 : {Path('~/bin/airflow_ctl.sh').expanduser()} <명령>" in text
        application.close()

    def test_dm_handling_guideline_also_fills_owner_mention_placeholder(
        self, tmp_path: Path, client: FakeSlackClient,
    ) -> None:
        """The non-owner DM instructions (dm_reply_system) use the same placeholder values as the
        channel ones. sensitive_guard.md puts `<<OWNER_MENTION>>` into a refusal, so an empty
        value sends the raw placeholder to a colleague."""
        profile = write_profile(
            tmp_path, airflow_ctl="~/bin/airflow_ctl.sh",
            plugins=["slack_cli_agent.plugin.airflow"],
        )
        prompts = profile.paths.prompts
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "sensitive_guard.md").write_text(
            "- 답변에 <<OWNER_MENTION>> 을 기재한다\n"
            "  <<OWNER_MENTION>> 님께 확인 부탁드릴게요.\n",
            encoding="utf-8",
        )
        (prompts / "never_disclose.md").write_text(
            "노출 금지. 제어 도구 <<AIRFLOW_CTL>>", encoding="utf-8",
        )
        application = Application(profile, client)
        text = application.dm_reply_system()
        assert "<<" not in text
        assert text.count("<@U_OWNER>") == 2
        assert str(Path("~/bin/airflow_ctl.sh").expanduser()) in text
        application.close()


class TestAdminCommandResponseFlat:
    """On a flat_reply channel answers go to the channel top level. Sending only admin command
    replies to a thread would split where answers appear within one channel."""

    def _app(self, profile: Profile, client: FakeSlackClient, flat: bool) -> Application:
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"C_FEED": {"name": "피드", "flat_reply": flat}}), encoding="utf-8"
        )
        return Application(profile, client)

    def test_flat_channel_posts_without_thread(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        self._app(profile, client, True)._reply("C_FEED", "1.1", "완료")
        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert posted and "thread_ts" not in posted[0]

    def test_posts_to_thread_when_general_channel(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        self._app(profile, client, False)._reply("C_FEED", "1.1", "완료")
        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert posted and posted[0].get("thread_ts") == "1.1"


class TestReviewRequesterScope:
    """A review turn is assembled with the trust level of the person who reacted.

    The review engine was fixed at OWNER trust with unlimited tools, so a channel trusted user
    could run an owner-permission turn with a single reaction. A non-owner only reads; a format
    review rewrite applies to the one message the bot pointed at. The owner is unchanged.
    """

    @staticmethod
    def _make_app(profile: Profile, client: FakeSlackClient) -> Application:
        profile.paths.root.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(
            json.dumps({"C_ONE": {"name": "하나", "trusted_users": ["U_TRUSTED"]}}),
            encoding="utf-8",
        )
        return Application(profile, client)

    @staticmethod
    def _request(
        app: Application, monkeypatch: pytest.MonkeyPatch, emoji: str, by_user: str
    ) -> tuple[Any, list[CompositionContext]]:
        from slack_cli_agent.engine.base import EngineRequest, EngineResponse

        task = app.review_tasks()[emoji]
        captured: list[ReviewTarget] = []
        monkeypatch.setattr(task, "run", captured.append)
        app.on_reaction(emoji, "C_ONE", "1.0", by_user)
        assert len(captured) == 1

        received: list[EngineRequest] = []

        class recorder:
            def invoke(self, request: EngineRequest, origin: Any = None) -> EngineResponse:
                received.append(request)
                return EngineResponse(
                    ok=True, body="", session_id="s", model_actual=None,
                    elapsed=0.0, turns=None, usage=None,
                )

        context_text: list[CompositionContext] = []

        class assembler:
            def compose(self, ctx: CompositionContext) -> str:
                context_text.append(ctx)
                return "지침"

        monkeypatch.setattr(app, "_composer", lambda: assembler())
        task._engine._invoker = recorder()
        task._engine.run("점검", None, False, requester=captured[0].requester)
        return received[0], context_text

    def test_trusted_user_postmortem_is_lookup_only(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from slack_cli_agent.engine.codex import _non_owner_reads_only
        from slack_cli_agent.engine.tool_selection import ToolAccess

        app = self._make_app(profile, client)
        for emoji in ("dango", "brain"):
            request, context_text = self._request(app, monkeypatch, emoji, "U_TRUSTED")
            assert request.trust_level is TrustLevel.TRUSTED, emoji
            assert request.tools.access is ToolAccess.ALLOWLIST, emoji
            assert not request.tools.can_act, (emoji, request.tools.names)
            assert _non_owner_reads_only(request), emoji
            assert context_text[0].principal.trust is TrustLevel.TRUSTED, emoji
            assert not context_text[0].full_authority, emoji

    def test_trusted_user_format_check_is_also_lookup_only(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Allowing the rewrite command prefix left other channels, other messages and arbitrary
        files open. A rewrite applies to the one message the bot pointed at."""
        from slack_cli_agent.engine.codex import _non_owner_reads_only

        app = self._make_app(profile, client)
        request, _ = self._request(app, monkeypatch, "pencil2", "U_TRUSTED")
        assert request.trust_level is TrustLevel.TRUSTED
        assert not request.tools.can_act, request.tools.names
        assert not any(name.startswith("Bash") for name in request.tools.names)
        assert _non_owner_reads_only(request)

    def test_format_check_gives_bot_a_way_to_write_corrected_copy(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        app = self._make_app(profile, client)
        task = app.review_tasks()["pencil2"]
        assert task._rewriter is not None

    def test_owner_check_is_same_as_now(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from slack_cli_agent.engine.tool_selection import ToolAccess

        app = self._make_app(profile, client)
        for emoji in ("dango", "brain"):
            request, context_text = self._request(app, monkeypatch, emoji, "U_OWNER")
            assert request.trust_level is TrustLevel.OWNER, emoji
            assert request.tools.access is ToolAccess.UNRESTRICTED, emoji
            assert context_text[0].principal.trust is TrustLevel.OWNER, emoji

    def test_owner_format_check_gets_correction_command_and_lookup_tool(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unlimited choice passes no --allowedTools to claude, and dontAsk mode then refuses
        Write, the rewrite Bash command and Slack lookups alike. An owner format review gets the
        Write it needs for the corrected file, the one rewrite command and read tools as an
        explicit allow list."""
        from slack_cli_agent.engine.tool_selection import ToolAccess

        app = self._make_app(profile, client)
        monkeypatch.setattr(app.tool_policy(), "_owner_tools", ("Write", "Edit", "Bash"))
        request, context_text = self._request(app, monkeypatch, "pencil2", "U_OWNER")
        names = request.tools.names
        assert request.trust_level is TrustLevel.OWNER
        assert request.tools.access is ToolAccess.ALLOWLIST
        assert f"Bash({app.rewrite_command()}:*)" in names
        assert "Write" in names
        assert "Read" in names
        # No bare shell and no editor; the one way to fix is the rewrite command.
        assert "Bash" not in names
        assert "Edit" not in names
        assert context_text[0].principal.trust is TrustLevel.OWNER

    def test_write_missing_for_owner_is_not_given_to_format_check_either(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = self._make_app(profile, client)
        policy = app.tool_policy()
        monkeypatch.setattr(policy, "_owner_tools", ("WebFetch",))
        request, _ = self._request(app, monkeypatch, "pencil2", "U_OWNER")
        assert "Write" not in request.tools.names
        assert not any(name.startswith("Bash(") and "rewrite" in name for name in request.tools.names)

    def test_owner_format_check_claude_command_carries_allowlist(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from slack_cli_agent.engine.claude import ClaudeEngine

        app = self._make_app(profile, client)
        monkeypatch.setattr(app.tool_policy(), "_owner_tools", ("Write", "Edit", "Bash"))
        request, _ = self._request(app, monkeypatch, "pencil2", "U_OWNER")
        args = ClaudeEngine(profile.primary_engine, profile)._tool_args(request, {})
        assert "--allowedTools" in args
        allowed = args[args.index("--allowedTools") + 1]
        assert f"Bash({app.rewrite_command()}:*)" in allowed
        assert "Write" in allowed

    def test_owner_format_check_claude_command_enables_bash_tool(
        self, profile: Profile, client: FakeSlackClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """claude does not recognise `Bash(<rewrite>:*)` in --tools as a builtin and turns Bash
        off, failing with "No such tool available: Bash". --tools must carry bare Bash while
        --allowedTools carries only the scoped rewrite; bare Bash is not in the allow list, so
        dontAsk still refuses any other command."""
        from slack_cli_agent.engine.claude import ClaudeEngine

        app = self._make_app(profile, client)
        monkeypatch.setattr(app.tool_policy(), "_owner_tools", ("Write", "Edit", "Bash"))
        request, _ = self._request(app, monkeypatch, "pencil2", "U_OWNER")
        cmd = ClaudeEngine(profile, app.settings).build_command(
            replace(request, session_id="s-1", model=request.model or "claude-sonnet-5")
        )
        tools = cmd[cmd.index("--tools") + 1].split(",")
        allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
        assert "Bash" in tools
        assert not any(name.startswith("Bash(") for name in tools)
        assert f"Bash({app.rewrite_command()}:*)" in allowed
        assert "Bash" not in allowed


class TestPromptCachePlacement:
    """Values that change per request collect at the end of the system prompt.

    The prompt cache reuses only an identical prefix, so a thread coordinate or watch run id in
    the middle forces everything after it to be rewritten for each new thread.
    """

    @staticmethod
    def _compose(app: Application, **kw: Any) -> str:
        principal = Principal(
            user_id=kw.pop("user_id"), channel=kw["channel"],
            trust=TrustLevel.GENERAL, is_direct_message=False,
        )
        return app._composer().compose(CompositionContext(
            principal=principal, channel_slug="general", turn_tier="read",
            watch_out_dir="/tmp/watch-out", **kw,
        ))

    def test_front_part_is_same_even_if_thread_and_request_values_differ(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        a = self._compose(
            app, user_id="U1", channel="C111", thread_ts="1762500000.000100",
            asker_name="가", asker_id="U1", watch_run_id="run-aaaa",
            people=(("가", "<@U1>"), ("나", "<@U2>")),
            files=({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},),
        )
        b = self._compose(
            app, user_id="U9", channel="C999", thread_ts="1762599999.000900",
            asker_name="다", asker_id="U9", watch_run_id="run-bbbb",
            people=(("다", "<@U9>"), ("라", "<@U8>")),
            files=({"name": "b.csv", "mimetype": "text/csv", "local_path": "/tmp/b.csv"},),
        )
        common = 0
        for x, y in zip(a, b, strict=False):
            if x != y:
                break
            common += 1
        prefix = a[:common]
        # No request value appears up to the trust tier line, so the same channel and tier reuse it.
        assert "[이 턴 권한" in prefix
        for value in ("C111", "1762500000", "run-aaaa", "a.png", "<@U1>"):
            assert value not in prefix
            assert value in a

    def test_same_request_value_gives_same_bytes(self, tmp_path: Path) -> None:
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        kw = {
            "user_id": "U1", "channel": "C1", "thread_ts": "1.2",
            "asker_id": "U1", "watch_run_id": "r",
        }
        assert self._compose(app, **dict(kw)) == self._compose(app, **dict(kw))

    def test_request_value_goes_to_head_of_user_prompt_and_content_is_same(self, tmp_path: Path) -> None:
        """Coordinates, watch run id and attachments leave the system prompt and enter the user
        prompt header block with the same wording."""
        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        principal = Principal(
            user_id="U1", channel="C111", trust=TrustLevel.GENERAL, is_direct_message=False,
        )
        kw: dict[str, Any] = {
            "principal": principal, "channel_slug": "general", "turn_tier": "read",
            "channel": "C111", "thread_ts": "1762500000.000100",
            "watch_run_id": "run-aaaa", "watch_out_dir": "/tmp/watch-out",
            "files": ({
                "name": "a.m4a", "mimetype": "audio/mp4", "local_path": "/tmp/a.m4a",
                "transcript": "들은 말",
            },),
            "missed_files": 1,
        }
        composer = app._composer()
        before = composer.compose(CompositionContext(**kw))
        ctx = CompositionContext(**kw, request_header=True)
        after = composer.compose(ctx)
        header = composer.request_header(ctx)

        for value in ("C111", "1762500000.000100", "run-aaaa", "/tmp/a.m4a", "들은 말"):
            assert value in before
            assert value not in after
            assert value in header
        for chunk in header.split("\n\n")[1:]:
            assert chunk in before
        assert len(after) < len(before)

    def test_two_requests_in_same_channel_have_byte_equal_prefix_across_all_pinned_sections(
        self, tmp_path: Path,
    ) -> None:
        """Two requests in the same channel differing only in thread, speaker, attachments and
        word-selected knowledge share every fixed section (through TurnTier) byte for byte.
        Composed with request_header=True, like the pipeline."""
        from slack_cli_agent.prompt.composer import SystemPromptComposer
        from slack_cli_agent.prompt.sections import TurnTierSection

        profile = write_profile(tmp_path)
        knowledge = profile.paths.knowledge
        knowledge.mkdir(parents=True, exist_ok=True)
        (knowledge / "_common.md").write_text("공통 지식 원문", encoding="utf-8")
        (knowledge / "_airflow.md").write_text(
            "<!-- when: 에어플로우 -->\n에어플로우 지식 원문", encoding="utf-8",
        )
        (knowledge / "_metabase.md").write_text(
            "<!-- when: 메타베이스 -->\n메타베이스 지식 원문", encoding="utf-8",
        )
        (knowledge / "general.md").write_text("채널 지식 원문", encoding="utf-8")
        app = Application.from_profile(profile, client=FakeSlackClient())
        composer = app._composer()

        def ctx(user: str, **kw: Any) -> CompositionContext:
            return CompositionContext(
                principal=Principal(
                    user_id=user, channel="C111", trust=TrustLevel.GENERAL,
                    is_direct_message=False,
                ),
                channel="C111", channel_slug="general", turn_tier="read",
                watch_out_dir="/tmp/watch-out", request_header=True, **kw,
            )

        ctx_a = ctx(
            "U1", prompt="에어플로우 DAG 봐줘", thread_ts="1762500000.000100",
            asker_name="가", asker_id="U1", watch_run_id="run-aaaa",
            files=({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},),
        )
        ctx_b = ctx(
            "U9", prompt="메타베이스 카드 봐줘", thread_ts="1762599999.000900",
            asker_name="다", asker_id="U9", watch_run_id="run-bbbb",
        )
        a, b = composer.compose(ctx_a), composer.compose(ctx_b)
        assert a == b
        header_a = composer.request_header(replace(ctx_a, session_header=True))
        header_b = composer.request_header(replace(ctx_b, session_header=True))
        assert "에어플로우 지식 원문" in header_a and "메타베이스 지식 원문" in header_b

        sections = app._prompt_sections()
        fixed_end = next(
            i for i, s in enumerate(sections) if isinstance(s, TurnTierSection)
        ) + 1
        fixed_only = SystemPromptComposer(composer._library, composer._knowledge, sections[:fixed_end])
        fixed_a = fixed_only.compose(ctx_a)
        assert fixed_a == fixed_only.compose(ctx_b)
        assert a.startswith(fixed_a) and b.startswith(fixed_a)
        assert "공통 지식 원문" in fixed_a
        assert "[이 턴 권한" in header_a and "[이 턴 권한" not in a
        for value in (
            "1762500000", "run-aaaa", "a.png", "<@U1>", "에어플로우 지식 원문",
            "메타베이스 지식 원문", "채널 지식 원문",
        ):
            assert value not in fixed_a

    @pytest.mark.parametrize("request_header", [False, True])
    def test_section_before_cache_boundary_has_no_per_turn_values(
        self, tmp_path: Path, request_header: bool,
    ) -> None:
        """Two turns of one thread, same speaker and tier, differing in every per-turn value
        render the sections before CacheBoundarySection byte for byte the same, with or
        without the request header."""
        from slack_cli_agent.prompt.sections import CacheBoundarySection

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        composer = app._composer()
        sections = app._prompt_sections()
        boundary = next(
            i for i, s in enumerate(sections) if isinstance(s, CacheBoundarySection)
        )
        cached = SystemPromptComposer(composer._library, composer._knowledge, sections[:boundary])
        principal = Principal(
            user_id="U1", channel="C111", trust=TrustLevel.OWNER, is_direct_message=False,
        )

        def ctx(**turn: Any) -> CompositionContext:
            return CompositionContext(
                principal=principal, channel="C111", channel_slug="general",
                turn_tier="owner", request_header=request_header, **turn,
            )

        first = ctx(
            prompt="에어플로우 봐줘", thread_ts="1762500000.000100", asker_name="가",
            asker_id="U1", watch_run_id="run-aaaa", watch_out_dir="/tmp/watch-a",
            turn_reads_only=True, people=(("가", "<@U1>"), ("나", "<@U2>")),
            files=({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},),
            missed_files=1, unaddressed=True,
        )
        second = ctx(
            prompt="배포해줘", thread_ts="1762500000.000100", asker_name="가",
            asker_id="U1", watch_run_id="run-bbbb", watch_out_dir="/tmp/watch-b",
            turn_acting_tools=("Bash(ops_ctl.sh:*)",),
        )
        text = cached.compose(first)
        assert text == cached.compose(second)
        for value in ("run-aaaa", "/tmp/watch-a", "a.png", "ops_ctl", "1762500000"):
            assert value not in text
        assert "run-aaaa" in composer.compose(first) or request_header

    def test_per_request_section_comes_after_pinned_section(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import (
            AskerSection,
            AttachmentSection,
            AuthoritySection,
            CacheBoundarySection,
            PresentPeopleSection,
            SilenceRuleSection,
            ThreadCoordsSection,
            TurnTierSection,
            WatchBackgroundSection,
            WatchSection,
        )

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        kinds = [type(s) for s in app._prompt_sections()]
        boundary = kinds.index(CacheBoundarySection)
        assert kinds.index(AuthoritySection) < boundary
        assert kinds.index(WatchSection) < boundary
        for variable in (
            TurnTierSection, AskerSection, PresentPeopleSection, ThreadCoordsSection,
            WatchBackgroundSection, AttachmentSection,
        ):
            assert kinds.index(variable) > boundary
        assert kinds.index(SilenceRuleSection) > kinds.index(AttachmentSection)


class TestOpsReportAdminChannel:
    """Learning, the daily DM check and restart results go to the admin channel
    (troubleshoot_channel), or to the owner DM when that is empty."""

    def test_sends_to_troubleshoot_channel(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(write_profile(tmp_path, owner_dm="D_FIXED"), client=client)

        assert app._notify_admin("본문") is True

        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert [p["channel"] for p in posted] == ["C_TROUBLE"]

    def test_sends_to_owner_dm_if_empty(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(
            write_profile(tmp_path, owner_dm="D_FIXED", troubleshoot_channel=""), client=client
        )

        app._notify_admin("본문")

        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert [p["channel"] for p in posted] == ["D_FIXED"]

    def test_every_owner_notification_goes_to_the_admin_channel(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(write_profile(tmp_path, owner_dm="D_FIXED"), client=client)

        assert app._notify_owner("엔진 전환") is True
        app.pending_report().save("밀린 보고")
        app.pending_report().flush()

        posted = [kw for name, kw in client.calls if name == "chat_postMessage"]
        assert [p["channel"] for p in posted] == ["C_TROUBLE", "C_TROUBLE"]


def test_catchup_retry_standby_persists_after_restart(profile: Profile, client: FakeSlackClient) -> None:
    Application(profile, client)._catchup()._queue_retry(["C1"])

    restarted = Application(profile, client)._catchup()

    assert "C1" in restarted._pending
