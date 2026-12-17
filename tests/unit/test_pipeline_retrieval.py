"""Retrieval excerpts reach the request header of OWNER_TRUSTED turns only."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, write_profile
from test_pipeline import FakeComposer, build_pipeline, fail_response, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.settings import RuntimeSettings, retrieval_config_from
from slack_cli_agent.core import pipeline as pipeline_module
from slack_cli_agent.core.application import Application
from slack_cli_agent.guard.plan_start import strip_request_header
from slack_cli_agent.prompt.request_header import render_request_header
from slack_cli_agent.prompt.retrieval import HEADER_TEXT, RetrievalConfig, RetrievalRoot
from slack_cli_agent.prompt.sections import CompositionContext

NOTE = "Topics/지식/정산.md"
BODY = "정산 배치는 매일 새벽에 돌고 실패하면 재처리 큐로 간다."


class _HeaderComposer(FakeComposer):
    """Puts the excerpts into the header the way the real composer does."""

    def __init__(self, known: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.known = known

    def request_header(self, ctx: Any) -> str:
        return ctx.request_excerpts

    def knowledge_paths(self, ctx: Any) -> tuple[str, ...]:
        return self.known


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    note = root / NOTE
    note.parent.mkdir(parents=True)
    note.write_text(f"# 정산 배치\n\n{BODY}\n", encoding="utf-8")
    return root


def _config(vault: Path, **kw: Any) -> RetrievalConfig:
    return RetrievalConfig(
        roots=(RetrievalRoot(str(vault), "vault"),), min_score=0.1, **kw,
    )


class _Spy:
    def __init__(self) -> None:
        self.calls = 0
        self.queries: list[str] = []

    def __call__(self, query: str, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        self.queries.append(query)
        return self.real(query, *args, **kwargs)

    real = staticmethod(pipeline_module.retrieve)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    probe = _Spy()
    monkeypatch.setattr(pipeline_module, "retrieve", probe)
    return probe


def _build(vault: Path, responses: list[Any], composer: Any = None, **kw: Any):
    pipeline, parts = build_pipeline(responses=responses, composer=composer or _HeaderComposer())
    config = _config(vault, **kw)
    pipeline._retrieval_config = lambda: config
    return pipeline, parts


def _dm(**kw: Any):
    return make_ctx(channel="D1", user="UOWNER", text="정산 배치 실패 재처리", **kw)


class TestTier:
    def test_searches_only_in_owner_full_authority_turn(self, vault: Path, spy: _Spy) -> None:
        pipeline, parts = _build(vault, [ok_response()] * 3)
        pipeline.handle(make_ctx(channel="C1", user="UOWNER", text="정산 배치 실패 재처리"))
        pipeline.handle(make_ctx(channel="C1", user="U_OTHER", text="정산 배치 실패 재처리"))
        assert spy.calls == 0
        pipeline.handle(_dm())
        assert spy.calls == 1
        assert [HEADER_TEXT in c.prompt for c in parts["runner"].calls] == [False, False, True]

    def test_the_query_is_this_requests_sentence(self, vault: Path, spy: _Spy) -> None:
        pipeline, _ = _build(vault, [ok_response()])
        pipeline.handle(_dm())
        assert spy.queries == ["정산 배치 실패 재처리"]


class TestOnce:
    def test_new_session_retry_searches_once_and_excerpt_is_loaded_again(self, vault: Path, spy: _Spy) -> None:
        pipeline, parts = _build(vault, [fail_response("nonzero_exit"), ok_response()])
        pipeline.handle(_dm())
        first, retry = parts["runner"].calls
        assert spy.calls == 1
        assert retry.resume is False
        assert BODY in first.prompt and BODY in retry.prompt


class TestOff:
    def test_when_off_it_does_not_search(self, vault: Path, spy: _Spy) -> None:
        pipeline, parts = _build(vault, [ok_response()], enabled=False)
        pipeline.handle(_dm())
        assert spy.calls == 0
        assert "retrieval_count" not in parts["runner"].calls[0].budget_report

    def test_if_the_byte_limit_is_0_or_less_it_does_not_search(self, vault: Path, spy: _Spy) -> None:
        pipeline, _ = _build(vault, [ok_response()], max_bytes=0)
        pipeline.handle(_dm())
        assert spy.calls == 0

    def test_no_search_without_config(self, spy: _Spy) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()], composer=_HeaderComposer())
        pipeline.handle(_dm())
        assert spy.calls == 0

    def test_config_default_is_turned_off(self) -> None:
        assert RuntimeSettings().retrieval_config().enabled is False
        assert retrieval_config_from({"enabled": "true"}).enabled is False
        cfg = retrieval_config_from({"enabled": True, "max_bytes": 900, "top_k": 2, "min_score": 0.5})
        assert (cfg.enabled, cfg.max_bytes, cfg.top_k, cfg.min_score) == (True, 900, 2, 0.5)


class TestDedup:
    def test_next_turn_of_same_session_omits_already_loaded_paths_and_reload_after_reset(
        self, vault: Path, spy: _Spy,
    ) -> None:
        composer = _HeaderComposer()
        pipeline, parts = _build(vault, [ok_response()] * 3, composer=composer)
        pipeline.handle(_dm(ts="1.1", thread_ts="1.1"))
        pipeline.handle(_dm(ts="1.2", thread_ts="1.1"))
        first, second = parts["runner"].calls
        assert second.resume is True
        assert BODY in first.prompt and BODY not in second.prompt
        # A fingerprint change opens a new session, which has seen none of it.
        composer.instruction_fingerprint = lambda ctx: "changed"  # type: ignore[attr-defined]
        pipeline.handle(_dm(ts="1.3", thread_ts="1.1"))
        third = parts["runner"].calls[2]
        assert third.resume is False
        assert BODY in third.prompt

    def test_knowledge_documents_already_in_the_guideline_are_excluded(self, vault: Path, spy: _Spy) -> None:
        composer = _HeaderComposer(known=(str(vault / NOTE),))
        pipeline, parts = _build(vault, [ok_response()], composer=composer)
        pipeline.handle(_dm())
        assert BODY not in parts["runner"].calls[0].prompt


class TestAudit:
    def test_audit_item_carries_only_size_and_count(self, vault: Path, spy: _Spy) -> None:
        pipeline, parts = _build(vault, [ok_response()])
        pipeline.handle(_dm())
        report = parts["runner"].calls[0].budget_report
        assert report["retrieval_count"] == 1
        assert report["retrieval_excerpt_bytes"] > 0
        assert report["retrieval_ms"] >= 0
        assert report["retrieval_read_failures"] == 0
        dumped = json.dumps(report, ensure_ascii=False)
        assert BODY not in dumped and NOTE not in dumped


class TestRealComposer:
    OWNER = Principal(user_id="U_OWNER", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True)

    def _ctx(self, **kw: Any) -> CompositionContext:
        base: dict[str, Any] = {
            "principal": self.OWNER, "channel": "D1", "thread_ts": "1.1", "prompt": "정산",
            "turn_tier": "owner_trusted", "request_header": True, "watch_out_dir": "/tmp/watch-out",
        }
        base.update(kw)
        return CompositionContext(**base)

    def test_header_carries_the_excerpt_and_it_is_stripped_exactly_from_the_plan_input(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        composer = app._composer()
        excerpts = f"{HEADER_TEXT}\n> 정산 배치\n> 경로: /x/정산.md\n> [12:30:01 누가 -> 누구]\n> {BODY}"
        header = composer.request_header(self._ctx(request_excerpts=excerpts))  # type: ignore[attr-defined]
        assert HEADER_TEXT in header and BODY in header
        conversation = "[13:52:28 이종선 <@U5> -> 구치파치]\n정산 알려줘"
        assert strip_request_header(header + "\n\n" + conversation) == conversation
        app.close()

    def test_even_with_an_excerpt_the_fingerprint_and_system_guideline_are_the_same(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        composer = app._composer()
        plain = self._ctx()
        withx = replace(plain, request_excerpts=f"{HEADER_TEXT}\n> a\n> b")
        assert composer.instruction_fingerprint(plain) == composer.instruction_fingerprint(withx)  # type: ignore[attr-defined]
        assert composer.compose_with_report(plain) == composer.compose_with_report(withx)
        assert render_request_header(replace(withx, library=composer._library)) != ""  # type: ignore[attr-defined]
        app.close()
