"""Shadow evaluation answers a source question blind and never writes to the source channel."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from test_application import FakeSlackClient, write_profile

from slack_cli_agent.core.application import Application
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.shadow.service import (
    FAILED_NOTICE,
    MAX_REQUEST_ATTEMPTS,
    ShadowService,
    TurnResult,
    blind_violations,
    is_question,
    shadow_pairs,
    tool_calls_in,
)
from slack_cli_agent.shadow.store import ShadowStore
from slack_cli_agent.storage.database import Database

SOURCE, TARGET = "CSRC", "CSHADOW"
Q_TS = f"{datetime(2026, 11, 2, 10, 0, tzinfo=KST).timestamp():.6f}"


@contextmanager
def _slot() -> Iterator[None]:
    yield


class _Api:
    def __init__(self, history: list[dict[str, Any]], replies: list[dict[str, Any]] | None = None) -> None:
        self.history = history
        self.replies = replies or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, method: str, **params: Any) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "conversations.history":
            if "latest" in params:
                return {"messages": [m for m in self.history if m["ts"] == params["latest"]]}
            return {"messages": [m for m in self.history if float(m["ts"]) > float(params["oldest"])]}
        if method == "chat.getPermalink":
            return {"permalink": f"https://x.slack.com/archives/{SOURCE}/p1"}
        if method == "conversations.info":
            return {"channel": {"name": "people-support"}}
        if method == "conversations.replies":
            return {"messages": self.replies}
        raise AssertionError(method)


def _service(
    tmp_path: Path, api: _Api | None, turn: TurnResult, *, now: float, judge: bool = False,
) -> tuple[ShadowService, list[tuple[str, str | None, str]], list[str]]:
    posts: list[tuple[str, str | None, str]] = []
    prompts: list[str] = []
    db = Database(tmp_path / "state.db")
    db.migrate()

    def post(channel: str, thread_ts: str | None, text: str) -> str:
        posts.append((channel, thread_ts, text))
        return f"9{len(posts)}.0"

    def run_turn(prompt: str, channel: str, request_id: str) -> TurnResult:
        prompts.append(prompt)
        return turn

    service = ShadowService(
        store=ShadowStore(db, now=lambda: now), source_api=api, post=post, run_turn=run_turn,
        pairs=lambda: {TARGET: SOURCE}, judge_enabled=lambda ch: judge, name_of=lambda u: f"이름{u}",
        audit=lambda kind, **f: None, requests_path=tmp_path / "shadow_requests.json",
        bot_name="구치파치", now=lambda: now,
    )
    return service, posts, prompts


def _question(ts: str = Q_TS, **extra: Any) -> dict[str, Any]:
    return {"ts": ts, "user": "U1", "text": "법인카드 한도 올리려면?", **extra}


def test_question_selection_takes_only_top_level_posts_by_humans() -> None:
    assert is_question(_question())
    assert is_question(_question(subtype="file_share"))
    assert not is_question(_question(bot_id="B1"))
    assert not is_question(_question(subtype="channel_join"))
    assert not is_question(_question(thread_ts="1.0"))
    assert not is_question({"ts": Q_TS, "user": "U1", "text": "  "})


def test_blind_violation_is_source_access_and_dateless_slack_search() -> None:
    compact = Q_TS.replace(".", "")
    calls = [
        ("mcp__slack__conversations_replies", json.dumps({"channel_id": SOURCE})),
        ("Read", f"https://x.slack.com/archives/C9/p{compact}"),
        ("mcp__slack__conversations_search_messages", json.dumps({"query": "한도"})),
        ("mcp__slack__conversations_search_messages", json.dumps({"query": "한도 before:2026-11-03"})),
        ("mcp__notion__notion-search", json.dumps({"query": "한도"})),
    ]
    assert blind_violations(calls, SOURCE, Q_TS) == [
        "Read 가 원본 채널이나 원본 글을 열었다",
        "mcp__slack__conversations_replies 가 원본 채널이나 원본 글을 열었다",
        "슬랙 검색에 질문일 이하 before: 가 없다",
    ]
    ok = [("mcp__slack__conversations_search_messages", json.dumps({"query": "한도 before:2026-11-02"}))]
    assert blind_violations(ok, SOURCE, Q_TS) == []


def test_extracts_tool_calls_from_execution_record(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join([
        json.dumps({"message": {"content": [{"type": "tool_use", "name": "Grep", "input": {"pattern": "a"}}]}}),
        json.dumps({"payload": {"type": "function_call", "namespace": "mcp__slack",
                                "name": "search", "arguments": "{\"q\":1}"}}),
        json.dumps({"message": {"content": [{"type": "text", "text": SOURCE}]}}),
        "not json",
    ]), encoding="utf-8")
    assert tool_calls_in(path) == (("Grep", '{"pattern": "a"}'), ("mcp__slack.search", '{"q":1}'))
    assert tool_calls_in(tmp_path / "없음.jsonl") is None
    assert tool_calls_in(None) is None


def test_extracts_tool_calls_even_with_a_node_whose_type_value_is_not_a_string(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join([
        json.dumps({"message": {"content": [{"type": {"kind": "x"}, "name": "Bad"}]}}),
        json.dumps({"message": {"content": [{"type": ["tool_use"], "name": "Bad2"}]}}),
        json.dumps({"message": {"content": [{"type": "tool_use", "name": "Grep", "input": {"pattern": "a"}}]}}),
    ]), encoding="utf-8")
    assert tool_calls_in(path) == (("Grep", '{"pattern": "a"}'),)


def test_a_first_seen_source_is_watched_from_now(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, posts, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 60)
    service.tick(_slot)
    assert posts == []


def test_new_question_is_posted_as_link_and_blind_answer(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, posts, prompts = _service(
        tmp_path, api, TurnResult(True, "답입니다\n[[RECIPIENT:ASKER]]", ()), now=float(Q_TS) + 60,
    )
    service._store.mark_seen(SOURCE, f"{float(Q_TS) - 1:.6f}")
    service.tick(_slot)
    assert posts[0][0] == TARGET and posts[0][1] is None
    assert posts[0][2].startswith("[질문 원문 11/02 10:00](https://x.slack.com/")
    assert posts[1] == (TARGET, "91.0", "답입니다")
    assert "before:2026-11-02" in prompts[0] and "people-support" in prompts[0] and "이름U1" in prompts[0]
    assert service._store.item(SOURCE, Q_TS)["status"] == "answered"
    assert service._store.seen(SOURCE) == Q_TS
    assert all(ch == TARGET for ch, _, _ in posts)
    service.tick(_slot)
    assert len(posts) == 2


def test_displays_violations_and_uncheckables_below_the_answer(tmp_path: Path) -> None:
    api = _Api([_question()])
    calls = (("mcp__slack__conversations_replies", SOURCE),)
    service, posts, _ = _service(tmp_path, api, TurnResult(True, "답", calls), now=float(Q_TS) + 60)
    service._store.mark_seen(SOURCE, "1.0")
    service.tick(_slot)
    assert posts[1][2].endswith("> 블라인드 위반 : mcp__slack__conversations_replies 가 원본 채널이나 원본 글을 열었다")

    api2 = _Api([_question()])
    service2, posts2, _ = _service(tmp_path / "b", api2, TurnResult(True, "답", None), now=float(Q_TS) + 60)
    service2._store.mark_seen(SOURCE, "1.0")
    service2.tick(_slot)
    assert "블라인드 위반 검사 : 실행 기록을 읽지 못해 검사하지 못했다" in posts2[1][2]


def test_failure_is_reported_only_the_third_time_and_same_link_is_reused(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, posts, _ = _service(tmp_path, api, TurnResult(False, "", None), now=float(Q_TS) + 60)
    service._store.mark_seen(SOURCE, "1.0")
    service.tick(_slot)
    assert len(posts) == 1
    service.tick(_slot)
    assert len(posts) == 1
    service.tick(_slot)
    assert posts[1:] == [(TARGET, "91.0", FAILED_NOTICE)]
    assert service._store.item(SOURCE, Q_TS)["attempts"] == 3
    service.tick(_slot)
    assert len(posts) == 2


def test_does_not_read_and_logs_if_no_user_token(tmp_path: Path, caplog: Any) -> None:
    service, posts, _ = _service(tmp_path, None, TurnResult(True, "답", ()), now=float(Q_TS))
    service.tick(_slot)
    assert posts == []
    assert "사용자 세션 토큰이 없어" in caplog.text


def test_retroactive_request_goes_through_past_questions_and_deletes_file(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, posts, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 86400)
    (tmp_path / "shadow_requests.json").write_text(json.dumps([{"target": TARGET, "days": 2}]))
    service.tick(_slot)
    assert [p[2] for p in posts][1:] == ["답"]
    assert not (tmp_path / "shadow_requests.json").exists()


class _FlakyApi(_Api):
    def __init__(self, history: list[dict[str, Any]], failures: int) -> None:
        super().__init__(history)
        self.failures = failures

    def __call__(self, method: str, **params: Any) -> dict[str, Any]:
        if method == "conversations.history" and self.failures:
            self.failures -= 1
            raise OSError("일시 오류")
        return super().__call__(method, **params)


def test_failed_backfill_request_stays_with_same_oldest_and_retries_without_duplicates(tmp_path: Path) -> None:
    api = _FlakyApi([_question()], failures=1)
    service, posts, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 86400)
    path = tmp_path / "shadow_requests.json"
    path.write_text(json.dumps([{"target": TARGET, "days": 2}]))
    service.tick(_slot)
    kept = json.loads(path.read_text())
    assert len(kept) == 1 and posts == []
    service.tick(_slot)
    assert not path.exists()
    assert [p[2] for p in posts][1:] == ["답"]
    service.tick(_slot)
    assert [p[2] for p in posts].count("답") == 1


def test_only_succeeded_requests_leave_the_file(tmp_path: Path) -> None:
    api = _FlakyApi([_question()], failures=1)
    service, _, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 86400)
    path = tmp_path / "shadow_requests.json"
    path.write_text(json.dumps([
        {"target": TARGET, "days": 2, "oldest": "1.0"}, {"target": TARGET, "days": 3, "oldest": "2.0"},
    ]))
    service.tick(_slot)
    kept = json.loads(path.read_text())
    assert [r["oldest"] for r in kept] == ["1.0"]


def test_persistently_failing_request_is_dropped_at_the_cap_with_a_log(tmp_path: Path, caplog: Any) -> None:
    api = _FlakyApi([_question()], failures=10**6)
    service, _, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 86400)
    path = tmp_path / "shadow_requests.json"
    path.write_text(json.dumps([{"target": TARGET, "days": 2}]))
    for _ in range(MAX_REQUEST_ATTEMPTS):
        assert path.exists()
        service.tick(_slot)
    assert not path.exists()
    assert "소급 요청이" in caplog.text


def test_verdict_only_when_a_real_reply_exists_after_10_the_next_day(tmp_path: Path) -> None:
    next_day_9 = datetime(2026, 11, 3, 9, 0, tzinfo=KST).timestamp()
    next_day_11 = datetime(2026, 11, 3, 11, 0, tzinfo=KST).timestamp()
    replies = [_question(), {"ts": f"{float(Q_TS) + 100:.6f}", "user": "U2", "text": "재무팀에 요청"}]
    service, posts, prompts = _service(
        tmp_path, _Api([], replies), TurnResult(True, "판정 : 일부 맞음\n- 요지", ()),
        now=next_day_11, judge=True,
    )
    service._store.save({"source": SOURCE, "ts": Q_TS, "target": TARGET, "status": "answered",
                         "root_ts": "91.0", "question": "q", "answer": "a"})
    assert not _service(tmp_path / "c", None, TurnResult(True, "", ()), now=next_day_9)[0].is_due(
        service._store.item(SOURCE, Q_TS))
    service._store.mark_seen(SOURCE, "1.0")
    service.tick(_slot)
    assert posts == [(TARGET, "91.0", "판정 : 일부 맞음\n- 요지")]
    assert "이름U2] 재무팀에 요청" in prompts[0]
    assert service._store.item(SOURCE, Q_TS)["verdict"] == "일부 맞음"


def test_with_only_a_supplementary_post_by_the_asker_the_verdict_is_deferred(tmp_path: Path) -> None:
    next_day_11 = datetime(2026, 11, 3, 11, 0, tzinfo=KST).timestamp()
    replies = [_question(), {"ts": f"{float(Q_TS) + 100:.6f}", "user": "U1", "text": "추가로"}]
    service, posts, prompts = _service(tmp_path, _Api([], replies), TurnResult(True, "x", ()),
                                       now=next_day_11, judge=True)
    service._store.save({"source": SOURCE, "ts": Q_TS, "target": TARGET, "status": "answered"})
    service._store.mark_seen(SOURCE, "1.0")
    service.tick(_slot)
    assert posts == [] and prompts == []
    assert service._store.item(SOURCE, Q_TS)["judge_tried_on"] == "2026-11-03"


def test_channel_pair_is_the_shadow_source_of_extra(tmp_path: Path) -> None:
    class C:
        def __init__(self, extra: dict[str, Any]) -> None:
            self.extra = extra

    assert shadow_pairs({"A": C({"shadow_source": "S"}), "B": C({}), "D": C({"shadow_source": ""})}) == {"A": "S"}


def test_worker_service_has_shadow_loop(tmp_path: Path) -> None:
    app = Application(write_profile(tmp_path), FakeSlackClient())
    assert "shadow:loop" in app.worker_services(app.worker()).runner_names


def test_other_pairs_run_even_if_a_pair_source_is_unreadable(tmp_path: Path) -> None:
    dead_ts = f"{float(Q_TS) - 600:.6f}"

    class _Mixed(_Api):
        def __call__(self, method: str, **params: Any) -> dict[str, Any]:
            if params.get("channel") == "CDEAD":
                self.calls.append((method, params))
                raise RuntimeError("channel_not_found")
            return super().__call__(method, **params)

    api = _Mixed([_question()])
    service, posts, prompts = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 60)
    service._pairs = lambda: {"CSHADOW2": "CDEAD", TARGET: SOURCE}
    service._store.save({"source": "CDEAD", "ts": dead_ts, "target": "CSHADOW2", "status": "failed",
                         "attempts": 1, "root_ts": "80.0"})
    service._store.mark_seen(SOURCE, "1.0")
    service._store.mark_seen("CDEAD", "1.0")
    service.tick(_slot)
    assert [p[2] for p in posts if p[0] == TARGET][1:] == ["답"]
    assert len(prompts) == 1


def test_a_link_post_failure_still_counts_attempts_and_stops_at_three(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, _, prompts = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 60)
    link_posts: list[str] = []

    def no_post(channel: str, thread_ts: str | None, text: str) -> None:
        link_posts.append(text)

    service._post = no_post
    service._store.mark_seen(SOURCE, "1.0")
    for _ in range(5):
        service.tick(_slot)
    assert len(link_posts) == 3
    assert service._store.item(SOURCE, Q_TS)["attempts"] == 3
    assert prompts == []


def test_stops_at_three_even_if_engine_raises_exception(tmp_path: Path) -> None:
    api = _Api([_question()])
    service, posts, _ = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 60)
    turns: list[str] = []

    def boom(prompt: str, channel: str, request_id: str) -> TurnResult:
        turns.append(request_id)
        raise RuntimeError("engine crashed")

    service._run_turn = boom
    service._store.mark_seen(SOURCE, "1.0")
    for _ in range(5):
        service.tick(_slot)
    assert len(turns) == 3
    assert service._store.item(SOURCE, Q_TS)["attempts"] == 3
    assert len([p for p in posts if p[1] is None]) == 1
    assert [p[2] for p in posts if p[1] is not None] == [FAILED_NOTICE]


def test_round_without_slot_does_not_use_attempt_count(tmp_path: Path) -> None:
    from slack_cli_agent.plugin.hooks import SlotUnavailable

    @contextmanager
    def _busy() -> Iterator[None]:
        raise SlotUnavailable("no slot")
        yield  # pragma: no cover

    api = _Api([_question()])
    service, posts, prompts = _service(tmp_path, api, TurnResult(True, "답", ()), now=float(Q_TS) + 60)
    service._store.mark_seen(SOURCE, "1.0")
    for _ in range(3):
        with contextlib.suppress(SlotUnavailable):
            service.tick(_busy)
    item = service._store.item(SOURCE, Q_TS)
    assert item["attempts"] == 0
    assert item["status"] == "posting"
    service.tick(_slot)
    assert len(prompts) == 1
    assert [p[2] for p in posts] == [posts[0][2], "답"]
    assert service._store.item(SOURCE, Q_TS)["attempts"] == 1


def test_shadow_turn_effort_does_not_rise_with_source_text(tmp_path: Path) -> None:
    from types import SimpleNamespace

    app = Application(write_profile(tmp_path), FakeSlackClient())
    seen: list[str] = []

    class _Invoker:
        def invoke(self, request: Any, origin: Any) -> Any:
            seen.append(request.effort)
            return SimpleNamespace(ok=False, body="", session_id=None, engine=None)

    app._invoker = _Invoker()  # type: ignore[assignment]
    app._shadow_turn("원본 답글 : ultrathink 로 봐라", "C1", "shadow-judge-x")
    assert seen and seen[0] != "high"


def test_leaves_shadow_turn_usage_per_model_in_audit(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from slack_cli_agent.engine.base import MODEL_USAGE_KEY, ModelUsage
    from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND

    app = Application(write_profile(tmp_path), FakeSlackClient())
    record: list[tuple[str, dict[str, Any]]] = []
    app._audit = SimpleNamespace(record=lambda kind, **f: record.append((kind, f)))  # type: ignore[assignment]

    class _Invoker:
        def invoke(self, request: Any, origin: Any) -> Any:
            return SimpleNamespace(
                ok=False, body="", session_id="s-shadow", engine="claude", usage=None,
                model_asked="sonnet",
                model_usage={"claude-sonnet-4": ModelUsage(output_tokens=7, cost_usd=0.01)},
            )

    app._invoker = _Invoker()  # type: ignore[assignment]
    app._shadow_turn("질문", "C1", "shadow-judge-x")
    [(_, row)] = [r for r in record if r[0] == ENGINE_SPEND_KIND]
    assert row["purpose"] == "shadow_turn"
    assert row["channel"] == "C1"
    assert row[MODEL_USAGE_KEY]["claude-sonnet-4"]["output_tokens"] == 7
    assert row["session_id"] == "s-shadow"


def test_shadow_turn_without_per_model_table_writes_no_cost_row(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND

    app = Application(write_profile(tmp_path), FakeSlackClient())
    record: list[tuple[str, dict[str, Any]]] = []
    app._audit = SimpleNamespace(record=lambda kind, **f: record.append((kind, f)))  # type: ignore[assignment]

    class _Invoker:
        def invoke(self, request: Any, origin: Any) -> Any:
            return SimpleNamespace(ok=False, body="", session_id=None, engine="codex", usage=None,
                                   model_asked=None, model_usage=None)

    app._invoker = _Invoker()  # type: ignore[assignment]
    app._shadow_turn("질문", "C1", "shadow-x")
    assert not [r for r in record if r[0] == ENGINE_SPEND_KIND]
