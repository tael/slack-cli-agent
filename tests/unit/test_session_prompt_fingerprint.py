from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import FakeComposer, build_pipeline, make_ctx, ok_response
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.application import Application
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.sections import CompositionContext
from slack_cli_agent.session.manager import SYSTEM_PROMPT_RESET_REASON, SessionManager
from slack_cli_agent.session.ports import SessionKey, SessionRecord
from slack_cli_agent.session.store import SqliteSessionStore

KEY = SessionKey(scope="thread", key="C1:1")


def _manager(store) -> SessionManager:
    ids = iter(f"new-{i}" for i in range(1, 10))
    return SessionManager(store, RuntimeSettings(), now=lambda: 1000.0,
                          new_session_id=lambda: next(ids))


class TestVerdict:
    def test_the_same_fingerprint_continues(self, database) -> None:
        mgr = _manager(SqliteSessionStore(database))
        first = mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a")
        again = mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a")
        assert again.resume is True
        assert again.session_id == first.session_id
        assert again.reset_reason == ""

    def test_a_different_fingerprint_rebuilds_everything_in_a_new_session(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        first = mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a")
        changed = mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="b")
        assert changed.resume is False
        assert changed.rebuild_full is True
        assert changed.session_id != first.session_id
        assert changed.reset_reason == SYSTEM_PROMPT_RESET_REASON
        record = store.get(KEY)
        assert record is not None and record.prompt_fingerprint == "b"
        assert mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="b").resume is True

    @staticmethod
    def _old_row(store: SqliteSessionStore) -> None:
        store.put(SessionRecord(scope=KEY.scope, key=KEY.key, session_id="old", engine="claude",
                                created_at=999.0, last_seen_ts="", updated_at=999.0,
                                tier="owner"))

    def test_an_existing_row_without_a_fingerprint_is_not_continued_by_a_turn_that_gives_one(self, database) -> None:
        store = SqliteSessionStore(database)
        self._old_row(store)
        mgr = _manager(store)
        decision = mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a")
        assert decision.resume is False
        assert decision.session_id != "old"
        assert decision.reset_reason == SYSTEM_PROMPT_RESET_REASON
        record = store.get(KEY)
        assert record is not None and record.prompt_fingerprint == "a"
        assert mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a").resume is True

    def test_an_engine_that_does_not_use_the_fingerprint_continues_the_existing_row(self, database) -> None:
        store = SqliteSessionStore(database)
        self._old_row(store)
        decision = _manager(store).resolve(KEY, engine="claude", tier="owner")
        assert decision.resume is True
        assert decision.session_id == "old"

    def test_a_call_that_gives_no_fingerprint_does_not_compare(self, database) -> None:
        mgr = _manager(SqliteSessionStore(database))
        mgr.resolve(KEY, engine="claude", tier="owner", fingerprint="a")
        assert mgr.resolve(KEY, engine="claude", tier="owner").resume is True

    def test_retry_reset_also_records_fingerprint(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        mgr.reset(KEY, engine="claude", tier="owner", fingerprint="a")
        record = store.get(KEY)
        assert record is not None and record.prompt_fingerprint == "a"


class Test_fingerprint_stability:

    OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER,
                      is_direct_message=False)
    STRANGER = Principal(user_id="U_STRANGER", channel="C1", trust=TrustLevel.GENERAL,
                         is_direct_message=False)

    def _composer(self, tmp_path: Path) -> tuple[SystemPromptComposer, Path, Application]:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        composer = app._composer()
        assert isinstance(composer, SystemPromptComposer)
        return composer, profile.paths.prompts, app

    def _ctx(self, principal: Principal, **kwargs: Any) -> CompositionContext:
        base: dict[str, Any] = {
            "principal": principal, "channel_mode": "chat", "channel": "C1",
            "chat_level": "normal",
            "turn_tier": "owner" if principal.trust is TrustLevel.OWNER else "read",
            "request_header": True, "watch_out_dir": "/tmp/watch-out",
        }
        base.update(kwargs)
        return CompositionContext(**base)

    def _two_turns(self, principal: Principal) -> tuple[CompositionContext, CompositionContext]:
        first = self._ctx(
            principal, prompt="안녕", thread_ts="1.1", watch_run_id="run-1",
            asker_name="가", asker_id="U_A", people=(("가", "<@U_A>"), ("나", "<@U_B>")),
            turn_reads_only=True,
        )
        second = self._ctx(
            principal, prompt="정산 SQL 돌려줘", thread_ts="1.1", watch_run_id="run-2",
            asker_name="나", asker_id="U_B", unaddressed=True,
            people=(("가", "<@U_A>"), ("나", "<@U_B>"), ("다", "<@U_C>")),
            files=({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},),
            missed_files=1, turn_acting_tools=("Bash",),
        )
        return first, second

    def test_per_turn_changing_value_does_not_change_fingerprint(self, tmp_path: Path) -> None:
        composer, _prompts, app = self._composer(tmp_path)
        knowledge = app.profile.paths.knowledge
        knowledge.mkdir(parents=True, exist_ok=True)
        (knowledge / "_settlement.md").write_text(
            "<!-- when: 정산 -->\n정산 문서\n", encoding="utf-8",
        )
        for principal in (self.OWNER, self.STRANGER):
            first, second = self._two_turns(principal)
            assert composer.request_header(first) != composer.request_header(second)
            assert composer.instruction_fingerprint(first) == composer.instruction_fingerprint(second)
        app.close()

    def test_editing_the_guideline_file_changes_the_fingerprint(self, tmp_path: Path) -> None:
        composer, prompts, app = self._composer(tmp_path)
        ctx = self._ctx(self.OWNER, prompt="안녕", thread_ts="1.1")
        before = composer.instruction_fingerprint(ctx)
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "prompt_chat.md").write_text("고친 잡담 지침\n", encoding="utf-8")
        assert composer.instruction_fingerprint(ctx) != before
        app.close()

    @pytest.mark.parametrize("channel_mode", ["default", "chat"])
    def test_fingerprint_is_the_same_even_when_learning_lines_grow(self, tmp_path: Path, channel_mode: str) -> None:
        composer, _prompts, app = self._composer(tmp_path)
        knowledge = app.profile.paths.knowledge
        knowledge.mkdir(parents=True, exist_ok=True)
        doc = knowledge / "_rules.md"
        doc.write_text("규칙\n- 정정 1 <!-- learn:2026-11-09 -->\n", encoding="utf-8")
        ctx = self._ctx(self.OWNER, channel_mode=channel_mode)
        before_text = composer.compose(ctx)
        before = composer.instruction_fingerprint(ctx)
        doc.write_text(
            "규칙\n- 정정 1 <!-- learn:2026-11-09 -->\n- 정정 2 <!-- learn:2026-11-10 -->\n",
            encoding="utf-8",
        )
        # The deferred note no longer carries the count, so a
        # learned line added at night leaves a work-channel prompt unchanged;
        # a chat channel still carries the lines themselves.
        if channel_mode == "chat":
            assert composer.compose(ctx) != before_text
        assert composer.instruction_fingerprint(ctx) == before
        app.close()

    def test_a_non_learning_line_edit_changes_the_fingerprint_even_in_a_chat_channel(self, tmp_path: Path) -> None:
        composer, _prompts, app = self._composer(tmp_path)
        knowledge = app.profile.paths.knowledge
        knowledge.mkdir(parents=True, exist_ok=True)
        doc = knowledge / "_rules.md"
        doc.write_text("규칙 1\n- 정정 <!-- learn:2026-11-09 -->\n", encoding="utf-8")
        ctx = self._ctx(self.OWNER, channel_mode="chat")
        before = composer.instruction_fingerprint(ctx)
        doc.write_text("규칙 2\n- 정정 <!-- learn:2026-11-09 -->\n", encoding="utf-8")
        assert composer.instruction_fingerprint(ctx) != before
        app.close()

    def test_editing_pinned_knowledge_document_changes_fingerprint(self, tmp_path: Path) -> None:
        composer, _prompts, app = self._composer(tmp_path)
        knowledge = app.profile.paths.knowledge
        knowledge.mkdir(parents=True, exist_ok=True)
        (knowledge / "_rules.md").write_text("규칙 1\n", encoding="utf-8")
        ctx = self._ctx(self.OWNER)
        before = composer.instruction_fingerprint(ctx)
        (knowledge / "_rules.md").write_text("규칙 2\n", encoding="utf-8")
        assert composer.instruction_fingerprint(ctx) != before
        app.close()


class _FingerprintComposer(FakeComposer):

    def __init__(self) -> None:
        super().__init__()
        self.value = "fp-1"
        self.fingerprint_contexts: list[Any] = []

    def instruction_fingerprint(self, ctx: Any) -> str:
        self.fingerprint_contexts.append(ctx)
        return self.value


class TestPipeline:
    def test_the_same_guideline_continues_the_session(self) -> None:
        composer = _FingerprintComposer()
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response()], composer=composer,
        )
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        second = parts["runner"].calls[1]
        assert second.resume is True
        assert second.session_id == "sess-1"
        assert parts["audit"].records[-1]["context_reset"] is False

    def test_changed_guideline_opens_a_new_session_and_records_the_reason(self) -> None:
        composer = _FingerprintComposer()
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response(session_id="sess-2")], composer=composer,
        )
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        composer.value = "fp-2"
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        first, second = parts["runner"].calls
        assert second.resume is False
        assert second.session_id != first.session_id
        record = parts["audit"].records[-1]
        assert record["context_reset"] is True
        assert record["context_reset_reason"] == SYSTEM_PROMPT_RESET_REASON
        assert "지침이 바뀌어 새 세션으로 이어 갑니다" in second.prompt
        assert "지침이 바뀌어" not in first.prompt

    def test_an_engine_that_reloads_the_guideline_does_not_compare_fingerprints(self) -> None:
        composer = _FingerprintComposer()
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response()], composer=composer,
        )
        pipeline._engine.dedups_resumed_instructions = True  # type: ignore[misc]
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        composer.value = "fp-2"
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        assert parts["runner"].calls[1].resume is True
        assert composer.fingerprint_contexts == []

    def test_assembly_for_the_fingerprint_does_not_look_up_attendees_and_names(self) -> None:
        composer = _FingerprintComposer()
        pipeline, _parts = build_pipeline(responses=[ok_response()], composer=composer)
        pipeline.handle(make_ctx(user="U1", ts="1.1", thread_ts="1.1"))
        ctx = composer.fingerprint_contexts[0]
        assert ctx.people == ()
        assert ctx.asker_name == ""
        assert ctx.request_header is True

    def test_an_assembler_without_a_fingerprint_does_not_compare(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        assert parts["runner"].calls[1].resume is True


class TestEngineScope:
    def test_only_claude_family_keeps_first_guideline(self) -> None:
        from slack_cli_agent.engine.claude import ClaudeEngine
        from slack_cli_agent.engine.codex import CodexEngine
        from slack_cli_agent.engine.gemini import GeminiEngine

        assert ClaudeEngine.dedups_resumed_instructions is False
        assert CodexEngine.dedups_resumed_instructions is True
        assert GeminiEngine.dedups_resumed_instructions is True

    def test_the_alternate_engine_follows_the_engine_to_be_used_this_turn(self) -> None:
        from slack_cli_agent.engine.runner import FallbackEngine

        class _Primary:
            def resumes_with_opening_instructions(self) -> bool:
                return True

        class _Secondary:
            def resumes_with_opening_instructions(self) -> bool:
                return False

        fallback = FallbackEngine.__new__(FallbackEngine)
        fallback.primary = _Primary()  # type: ignore[assignment]
        fallback.secondary = _Secondary()  # type: ignore[assignment]

        class _Switch:
            def __init__(self, on: bool) -> None:
                self.on = on

            def load(self) -> bool:
                return self.on

            def is_approved(self) -> bool:
                return self.on

        fallback.switcher = _Switch(False)  # type: ignore[assignment]
        assert fallback.resumes_with_opening_instructions() is True
        fallback.switcher = _Switch(True)  # type: ignore[assignment]
        assert fallback.resumes_with_opening_instructions() is False
