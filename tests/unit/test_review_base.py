"""Tests for the shared ReviewTask flow in review/base.py."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from review_support import header_body_lines, recorded

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.review.base import (
    ReviewTarget,
    ReviewTask,
    model_effort_cell,
    run_info_rows,
)
from slack_cli_agent.review.ledger import ReviewLedger


class FakeMessageLookup:
    def __init__(self, msg: Mapping[str, Any] | None) -> None:
        self._msg = msg

    def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
        return self._msg


class FakeTranscript:
    def transcript(self, channel: str, thread_ts: str) -> str:
        return f"[대화록:{channel}:{thread_ts}]"


class FakeAnswerFinder:
    def __init__(self, record: Mapping[str, Any] | None = None) -> None:
        self._record = record

    def find(self, channel: str, thread_ts: str, text: str, msg_ts: str | None = None) -> Mapping[str, Any] | None:
        return self._record


class FakeReactions:
    def __init__(self) -> None:
        self.processing: list[tuple[str, str]] = []
        self.cleared: list[tuple[str, str]] = []

    def mark_processing(self, channel: str, ts: str) -> None:
        self.processing.append((channel, ts))

    def clear_processing(self, channel: str, ts: str) -> None:
        self.cleared.append((channel, ts))


class FakePermalinks:
    def permalink(self, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/{ts}"


class FakePublisher:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str | None, str, bool]] = []
        self._next_ts = 1

    def post(self, channel: str, thread_ts: str | None, text: str, *, rich: bool) -> str | None:
        self.posts.append((channel, thread_ts, text, rich))
        ts = f"parent.{self._next_ts}"
        self._next_ts += 1
        return ts


class FakeEngine:
    def __init__(self, responses: list[EngineResponse]) -> None:
        self._responses = list(responses)
        # The real caller carries these; without them the slow report fails silently and tests still pass.
        self.model = "모델"
        self.effort = "medium"
        self.calls: list[tuple[str, str | None, bool]] = []
        self.progress_logs: list[Path | None] = []
        self.request_ids: list[str] = []
        self.requesters: list[Any] = []

    def run(
        self, prompt: str, session_id: str | None, resume: bool, progress_log: Path | None = None,
        request_id: str = "", requester: Any = None,
    ) -> EngineResponse:
        self.calls.append((prompt, session_id, resume))
        self.progress_logs.append(progress_log)
        self.request_ids.append(request_id)
        self.requesters.append(requester)
        return self._responses.pop(0)


class FakeAudit:
    def __init__(self, fail: bool = False) -> None:
        self.rows: list[tuple[str, dict[str, Any]]] = []
        self._fail = fail

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        if self._fail:
            raise RuntimeError("기록 실패")
        self.rows.append((kind, {"channel": channel, "thread_ts": thread_ts, **fields}))


class FakeReviewProgress:
    """Stand-in for the progress port; the real one posts a Slack message and deletes it."""

    def __init__(self, log_path: Path | None = Path("/tmp/진행.log"), fail: bool = False) -> None:
        self._log_path = log_path
        self._fail = fail
        self.opened: list[tuple[str, str]] = []
        self.closed = 0

    @contextmanager
    def display(self, target: ReviewTarget, thread_ts: str) -> Iterator[Path | None]:
        if self._fail:
            raise RuntimeError("진행 표시를 열지 못했다")
        self.opened.append((target.channel, thread_ts))
        try:
            yield self._log_path
        finally:
            self.closed += 1


def _ok_response(body: str) -> EngineResponse:
    return EngineResponse(
        ok=True, body=body, session_id="s1", model_actual=None,
        elapsed=1.0, turns=1, usage=None,
    )


def _fail_response(body: str = "실패") -> EngineResponse:
    return EngineResponse(
        ok=False, body=body, session_id=None, model_actual=None,
        elapsed=1.0, turns=None, usage=None,
    )


class FakeReviewTask(ReviewTask):
    log_name = "fake_kind"
    emoji = "test"

    def build_prompt(self, target: ReviewTarget, *, transcript: str, flagged: str, question: str) -> str:
        return f"prompt:{flagged}"

    def header_title(self, target: ReviewTarget) -> str:
        return "head"

    def header_rows(
        self, target: ReviewTarget, record: Mapping[str, Any] | None, link: str
    ) -> list[tuple[str, str]]:
        return []


@dataclass
class Rig:
    ledger: ReviewLedger
    reactions: FakeReactions
    publisher: FakePublisher
    engine: FakeEngine
    message_lookup: FakeMessageLookup
    task: ReviewTask
    audit: FakeAudit


_MISSING = object()


def make_rig(database, *, msg=_MISSING, engine_responses=None, record=None, progress=None,
             audit=None, owner_only_channels=frozenset({"TS"}), slow_reporter=None,
             slots=None, slot_wait_sec=None, now=None) -> Rig:
    ledger = ReviewLedger(database, now)
    reactions = FakeReactions()
    publisher = FakePublisher()
    engine = FakeEngine(engine_responses or [_ok_response("요약===상세===상세내용")])
    message_lookup = FakeMessageLookup(
        {"thread_ts": "100.0", "text": "지목한 답변"} if msg is _MISSING else msg
    )
    audit = audit or FakeAudit()
    task = FakeReviewTask(
        ledger=ledger,
        message_lookup=message_lookup,
        transcript=FakeTranscript(),
        answer_finder=FakeAnswerFinder(record),
        reactions=reactions,
        permalinks=FakePermalinks(),
        publisher=publisher,
        engine=engine,
        troubleshoot_channel="TS",
        owner_only_channels=owner_only_channels,
        progress=progress,
        audit=audit,
        slow_reporter=slow_reporter,
        slots=slots,
        slot_wait_sec=slot_wait_sec,
    )
    return Rig(ledger, reactions, publisher, engine, message_lookup, task, audit)


class Test중복실행방지:
    def test_이미완료된대상은다시실행하지않는다(self, database) -> None:
        rig = make_rig(database)
        rig.ledger.complete("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []


class FakeSlots:
    def __init__(self, size: int) -> None:
        self.free = size
        self.acquired: list[float | None] = []
        self.released = 0

    def acquire(self, timeout: float | None = None) -> object | None:
        self.acquired.append(timeout)
        if self.free <= 0:
            return None
        self.free -= 1
        return object()

    def release(self, token: object) -> None:
        self.released += 1
        self.free += 1


_대상 = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)


class Test동시_실행_상한:
    """A slot is waited for only after the ledger key is taken; rejected or repeat reactions never queue."""

    def test_이미_한_대상은_자리를_기다리지_않는다(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=900)
        rig.ledger.complete("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(_대상)
        assert slots.acquired == []

    def test_진행_중인_대상의_반복_리액션도_자리를_기다리지_않는다(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=900)
        rig.ledger.begin("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(_대상)
        assert slots.acquired == []

    def test_꺼진_점검은_자리를_기다리지_않는다(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, owner_only_channels=frozenset())
        rig.task.run(_대상)
        assert slots.acquired == []

    def test_자리가_안_나면_원장을_되돌리고_기록한다(self, database, caplog) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=7)
        with caplog.at_level(logging.WARNING):
            rig.task.run(_대상)
        assert slots.acquired == [7]
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert "점검을 시작할 자리가 없다" in caplog.text

    def test_점검이_끝나면_자리를_돌려준다(self, database) -> None:
        slots = FakeSlots(1)
        rig = make_rig(database, slots=slots)
        rig.task.run(_대상)
        assert len(rig.engine.calls) == 1
        assert (slots.free, slots.released) == (1, 1)

    def test_점검이_실패해도_자리를_돌려준다(self, database) -> None:
        class BrokenMessageLookup:
            def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
                raise RuntimeError("조회 중단")

        slots = FakeSlots(1)
        rig = make_rig(database, slots=slots)
        rig.task._message_lookup = BrokenMessageLookup()
        rig.task.run(_대상)
        assert (slots.free, slots.released) == (1, 1)

    def test_자리를_오래_기다려도_실행_중에는_진행_중으로_남는다(self, database) -> None:
        """If slot waiting ate the ledger's run budget, a repeat reaction would start a second review."""
        clock = [0.0]

        class WaitingSlots(FakeSlots):
            def acquire(self, timeout: float | None = None) -> object | None:
                clock[0] += 900
                return super().acquire(timeout)

        rig = make_rig(database, slots=WaitingSlots(1), slot_wait_sec=900,
                       now=lambda: clock[0])
        seen: list[bool] = []
        inner = rig.engine.run

        def slow_run(*args: Any, **kwargs: Any) -> EngineResponse:
            clock[0] += 1000
            seen.append(rig.ledger.is_reviewed("fake_kind", "C1", "1.1"))
            return inner(*args, **kwargs)

        rig.engine.run = slow_run  # type: ignore[method-assign]
        rig.task.run(_대상)
        assert seen == [True]

    def test_자리_잡기가_예외를_내도_원장을_되돌리고_알린다(self, database) -> None:
        class BrokenSlots(FakeSlots):
            def acquire(self, timeout: float | None = None) -> object | None:
                raise OSError("슬롯 디렉터리 쓰기 실패")

        slots = BrokenSlots(1)
        rig = make_rig(database, slots=slots, slot_wait_sec=7)
        rig.task.run(_대상)
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert any("슬롯 디렉터리 쓰기 실패" in str(p) for p in rig.publisher.posts)
        assert slots.released == 0


class Test정상흐름:
    def test_요약과상세를나눠올린다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.publisher.posts) == 2
        parent_channel, parent_thread, parent_text, parent_rich = rig.publisher.posts[0]
        assert parent_channel == "TS"
        assert parent_thread is None
        assert "head" in parent_text and "요약" in parent_text
        assert parent_rich is True
        _detail_channel, detail_thread, detail_text, _ = rig.publisher.posts[1]
        assert detail_thread == "parent.1"
        assert detail_text == "상세내용"

    def test_리액션한_사람을_엔진에_넘긴다(self, database) -> None:
        """Without a requester the engine runs the review turn with owner privileges."""
        from slack_cli_agent.auth.principal import Principal, TrustLevel

        requester = Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)
        rig = make_rig(database)
        rig.task.run(ReviewTarget(
            channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True, requester=requester,
        ))
        assert rig.engine.requesters and set(rig.engine.requesters) == {requester}

    def test_완료기록을남긴다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        rec = recorded(rig.ledger, "fake_kind", "C1", "1.1")
        assert rec.status == "완료"
        assert rec.by == "U2"

    def test_처리중표시를달았다지운다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.reactions.processing == [("C1", "1.1")]
        assert rig.reactions.cleared == [("C1", "1.1")]

    def test_구분선이없으면전체를요약으로올린다(self, database) -> None:
        rig = make_rig(database, engine_responses=[_ok_response("구분선없는본문")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.publisher.posts) == 1
        assert "구분선없는본문" in rig.publisher.posts[0][2]


class Test대상이없을때:
    def test_메시지를못찾으면조용히포기한다(self, database) -> None:
        rig = make_rig(database, msg=None)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None


class Test모델호출실패:
    def test_실패하면기록을지우고안내를올린다(self, database) -> None:
        rig = make_rig(database, engine_responses=[_fail_response("엔진오류")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert len(rig.publisher.posts) == 1
        assert "엔진오류" in rig.publisher.posts[0][2]


class Test예외발생:
    def test_중간에예외가나면기록을지운다(self, database) -> None:
        class BrokenMessageLookup:
            def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
                raise RuntimeError("조회 중단")

        rig = make_rig(database)
        rig.task._message_lookup = BrokenMessageLookup()
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert len(rig.publisher.posts) == 1
        assert "중단" in rig.publisher.posts[0][2]


class Test표조립도우미:
    def test_model_effort_cell은실제모델이다르면함께보인다(self) -> None:
        rec = {"model": "opus", "model_actual": "sonnet", "effort": "high"}
        assert model_effort_cell(rec) == "opus (실제 sonnet) / high"

    def test_model_effort_cell은값이없으면물음표다(self) -> None:
        assert model_effort_cell(None) == "? / ?"

    def test_run_info_rows는기록이없으면못찾았다고적는다(self) -> None:
        assert run_info_rows(None) == [("실행 정보", "감사 기록에서 이 답변을 찾지 못해 뺐습니다")]

    def test_run_info_rows는턴수가있으면소요에함께적는다(self) -> None:
        rows = run_info_rows({"model": "opus", "effort": "high", "elapsed": 12.3, "num_turns": 4})
        assert rows == [("모델 / effort", "opus / high"), ("소요", "12.3초, 4턴")]


def make_header_task(cls: type[ReviewTask]) -> ReviewTask:
    """build_header touches none of the collaborators, so they are left as None."""
    없음 = cast(Any, None)
    return cls(
        ledger=없음, message_lookup=없음, transcript=없음, answer_finder=없음,
        reactions=없음, permalinks=없음, publisher=없음, engine=없음,
        troubleshoot_channel="TS",
    )


class Test머리말조립:
    """A requester line outside the table split same-kind values between table and plain text."""

    def test_요청자행이표안에들어간다(self) -> None:
        class 행있는점검(FakeReviewTask):
            def header_rows(self, target, record, link):
                return [("대화", target.channel_name)]

        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(행있는점검).build_header(target, None, "")
        assert header_body_lines(header) == [
            "| 항목 | 값 |",
            "|---|---|",
            "| 대화 | 회의방 |",
            "| 요청한 사람 | <@U1> |",
        ]

    def test_라벨은점검종류마다다르게둘수있다(self) -> None:
        class 지적받는점검(FakeReviewTask):
            requester_label = "지적한 사람"

        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(지적받는점검).build_header(target, None, "")
        assert "| 지적한 사람 | <@U1> |" in header

    def test_제목은최상위이고표뒤에구분선을둔다(self) -> None:
        """Body sections use `##`, so a `##` header title would read at the same level."""
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(FakeReviewTask).build_header(target, None, "")
        assert header.startswith("# ")
        assert not header.startswith("## ")
        assert header.rstrip().endswith("---")


class Test점검이_도는_동안_진행_신호를_낸다:
    """Without a progress signal, a long review is indistinguishable from the bot not working."""

    def test_엔진을_부르는_동안_진행_표시를_연다(self, database) -> None:
        진행 = FakeReviewProgress()
        rig = make_rig(database, progress=진행)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert 진행.opened == [("C1", "100.0")]
        assert 진행.closed == 1

    def test_진행_표시가_정한_로그_경로를_엔진에_넘긴다(self, database) -> None:
        """The tool hook writes this file and the display reads it; different paths freeze the display."""
        진행 = FakeReviewProgress(log_path=Path("/tmp/특정.log"))
        rig = make_rig(database, progress=진행)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.progress_logs == [Path("/tmp/특정.log")]

    def test_진행_표시가_없으면_로그_경로_없이_그대로_돈다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.progress_logs == [None]
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_진행_표시가_실패해도_점검은_끝낸다(self, database) -> None:
        """The display is cosmetic; it must not abort the review."""
        rig = make_rig(database, progress=FakeReviewProgress(fail=True))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"


class 재시도하는Task(FakeReviewTask):
    def retry_on_missing_split(self) -> bool:
        return True

    def missing_split_prompt(self) -> str:
        return "구분선을 넣어 다시 써라"


def _재시도_rig(database, 응답들) -> Rig:
    rig = make_rig(database, engine_responses=응답들)
    rig.task.__class__ = 재시도하는Task
    return rig


class Test재시도도_요청자를_넘긴다:
    """The retry continues the same session, where a missing requester would open owner-level tools."""

    @staticmethod
    def _요청자() -> Any:
        from slack_cli_agent.auth.principal import Principal, TrustLevel

        return Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)

    def test_구분선_재시도에_요청자를_넘긴다(self, database) -> None:
        requester = self._요청자()
        rig = _재시도_rig(database, [_ok_response("구분선없는본문"), _ok_response("요약===상세===상세내용")])
        rig.task.run(replace(_대상, requester=requester))
        assert len(rig.engine.calls) == 2
        assert rig.engine.requesters == [requester, requester]

    def test_내용_재작성에_요청자를_넘긴다(self, database) -> None:
        requester = self._요청자()
        rig = _내용점검_rig(database, [_ok_response("요약===상세===끊김"), _ok_response("새요약===상세===이어짐")])
        rig.task.run(replace(_대상, requester=requester))
        assert len(rig.engine.calls) == 2
        assert rig.engine.requesters == [requester, requester]


class Test게시_전_마무리:
    def test_finish_body_가_고친_본문을_게시한다(self, database) -> None:
        """A real subclass uses this hook to write a correction elsewhere and drop it from the body."""
        rig = make_rig(database, record={"answer": "답"})
        받은: list[Any] = []

        def 마무리(target: ReviewTarget, body: str, record: Any) -> str:
            받은.append((target.ts, body, record))
            return "고친요약===상세===고친상세"

        rig.task.finish_body = 마무리  # type: ignore[method-assign]
        rig.task.run(_대상)
        assert 받은 == [("1.1", "요약===상세===상세내용", {"answer": "답"})]
        assert "고친요약" in rig.publisher.posts[0][2]
        assert rig.publisher.posts[1][2] == "고친상세"


class Test세션ID는엔진이정한다:
    """The session ID format belongs to the CLI receiving the request, so the engine must choose it."""

    def test_점검은_세션_ID_를_직접_만들지_않는다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls[0][1] is None

    def test_재시도는_1차가_실제로_쓴_세션을_이어간다(self, database) -> None:
        """Without the engine-chosen ID the retry would land in a different conversation."""
        rig = _재시도_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id="엔진이-정한-id",
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
                _ok_response("요약===상세===상세내용"),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        _, 재시도_세션, 이어가기 = rig.engine.calls[1]
        assert (재시도_세션, 이어가기) == ("엔진이-정한-id", True)

    def test_재시도도_같은_상관관계_키를_쓴다(self, database) -> None:
        """One review calls the engine twice, so split keys would read as two reviews in aggregation."""
        rig = _재시도_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id="엔진이-정한-id",
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
                _ok_response("요약===상세===상세내용"),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.request_ids[0]
        assert rig.engine.request_ids[0] == rig.engine.request_ids[1]

    def test_1차가_세션_ID_를_안_주면_재시도하지_않는다(self, database) -> None:
        """Resuming with nothing to resume would attach to another conversation or fail."""
        rig = _재시도_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id=None,
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "구분선없는본문" in rig.publisher.posts[0][2]


class Test점검_실행_기록:
    """A review spends minutes of engine time, and with no audit row there is no basis for a timeout."""

    def test_엔진_호출마다_소요와_결과를_남긴다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(kind, fields)] = rig.audit.rows
        assert kind == "review"
        assert fields["review_kind"] == "fake_kind"
        assert fields["channel"] == "C1"
        assert fields["target_ts"] == "1.1"
        assert fields["elapsed"] == 1.0
        assert fields["ok"] is True
        assert fields["attempt"] == "main"

    def test_실패한_호출도_사유와_함께_남긴다(self, database) -> None:
        response = EngineResponse(
            ok=False, body="시간 초과", session_id=None, model_actual=None,
            elapsed=900.0, turns=None, usage=None, failure_reason="timeout", engine="gemini",
        )
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(_, fields)] = rig.audit.rows
        assert fields["ok"] is False
        assert fields["failure"] == "timeout"
        assert fields["elapsed"] == 900.0
        assert fields["engine"] == "gemini"

    def test_기록이_실패해도_점검은_끝난다(self, database) -> None:
        rig = make_rig(database, audit=FakeAudit(fail=True))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_기록기가_없어도_돈다(self, database) -> None:
        rig = make_rig(database)
        rig.task._audit = None
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"


class Test점검보고도소유자전용채널에만낸다:
    """A review report is model output built from the channel thread, so it crosses the same boundary."""

    def test_소유자전용이아니면점검을돌리지않는다(self, database) -> None:
        rig = make_rig(database, owner_only_channels=frozenset())
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []
        assert rig.publisher.posts == []

    def test_돌리지않은것을원장에도남기지않는다(self, database) -> None:
        """A leftover in-progress row would block the retry even after the setting is fixed."""
        rig = make_rig(database, owner_only_channels=frozenset())
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None

    def test_소유자전용이면그대로돈다(self, database) -> None:
        rig = make_rig(database, owner_only_channels=frozenset({"TS"}))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1

    def test_끌때사유를로그에남긴다(self, database, caplog) -> None:
        """Being switched off and never getting the reaction look the same without a logged reason."""
        with caplog.at_level(logging.WARNING):
            make_rig(database, owner_only_channels=frozenset())
        assert any("owner_only_channels" in r.getMessage() for r in caplog.records)


class Fake느린보고:
    def __init__(self, fail: bool = False) -> None:
        self.metas: list[Any] = []
        self._fail = fail

    def maybe_report(self, meta: Any) -> str | None:
        if self._fail:
            raise RuntimeError("보고 실패")
        self.metas.append(meta)
        return "TS:1.0"


def _느린_rig(database, reporter, *, elapsed: float) -> Rig:
    response = replace(_ok_response("요약===상세===상세내용"), elapsed=elapsed)
    return make_rig(database, engine_responses=[response], slow_reporter=reporter)


class Test점검이_느리면_보고한다:
    """Without a slow report, a review running near the timeout leaves only one number in the audit."""

    def test_기준을_넘으면_보고를_낸다(self, database) -> None:
        reporter = Fake느린보고()
        _느린_rig(database, reporter, elapsed=900.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        assert len(reporter.metas) == 1

    def test_보고에_엔진이_돌린_값이_담긴다(self, database) -> None:
        reporter = Fake느린보고()
        _느린_rig(database, reporter, elapsed=900.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        meta = reporter.metas[0]
        assert meta.elapsed_wall == 900.0
        assert meta.channel == "C1"
        assert meta.channel_name == "일반"
        # The flagged message text; without the input the delay cannot be read.
        assert meta.text == "지목한 답변"

    def test_기준_판정은_보고자가_한다(self, database) -> None:
        """Filtering here too would put the threshold in two places that can drift apart."""
        reporter = Fake느린보고()
        _느린_rig(database, reporter, elapsed=1.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        assert len(reporter.metas) == 1

    def test_보고가_터져도_점검_결과는_나간다(self, database) -> None:
        reporter = Fake느린보고(fail=True)
        rig = _느린_rig(database, reporter, elapsed=900.0)

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert any("요약" in text for _, _, text, _ in rig.publisher.posts)

    def test_구분선_재시도도_보고_대상이다(self, database) -> None:
        """The first call can be fast while the retry is slow, so skipping retries would hide that span."""
        reporter = Fake느린보고()
        first = replace(_ok_response("구분선 없는 본문"), elapsed=1.0, session_id="S1")
        retry = replace(_ok_response("요약===상세===상세내용"), elapsed=900.0, session_id="S1")
        rig = make_rig(database, engine_responses=[first, retry], slow_reporter=reporter)
        rig.task.__class__ = 재시도하는Task

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert [meta.elapsed_wall for meta in reporter.metas] == [1.0, 900.0]

    def test_재시도_보고는_이어붙인_세션이라고_적는다(self, database) -> None:
        reporter = Fake느린보고()
        first = replace(_ok_response("구분선 없는 본문"), elapsed=1.0, session_id="S1")
        retry = replace(_ok_response("요약===상세===상세내용"), elapsed=900.0, session_id="S1")
        rig = make_rig(database, engine_responses=[first, retry], slow_reporter=reporter)
        rig.task.__class__ = 재시도하는Task

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert [meta.resume for meta in reporter.metas] == [False, True]

    def test_보고자가_없어도_점검은_돈다(self, database) -> None:
        rig = make_rig(database)

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert any("요약" in text for _, _, text, _ in rig.publisher.posts)


class Test점검_기록의_모델_칸:
    """Putting the actual model in the model field made the requested model disappear from records."""

    def test_요청한_모델이_model_칸에_들어간다(self, database) -> None:
        응답 = replace(_ok_response("요약===상세===상세"), model_asked="claude-opus-5")
        rig = make_rig(database, engine_responses=[응답])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert fields["model"] == "claude-opus-5"

    def test_실제로_돈_모델은_따로_들어간다(self, database) -> None:
        응답 = replace(
            _ok_response("요약===상세===상세"), model_asked="claude-opus-5",
            model_actual="claude-haiku-4-5",
        )
        rig = make_rig(database, engine_responses=[응답])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert fields["model"] == "claude-opus-5"
        assert fields["model_actual"] == "claude-haiku-4-5"

    def test_모르면_실제_칸을_안_넣는다(self, database) -> None:
        응답 = replace(_ok_response("요약===상세===상세"), model_asked="claude-opus-5")
        rig = make_rig(database, engine_responses=[응답])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert "model_actual" not in fields


class 내용점검Task(FakeReviewTask):
    """Counts each break marker in the detail as one problem."""

    def content_problems(self, detail: str) -> list[str]:
        return [f"끊김 {detail.count('끊김')}건"] * min(detail.count("끊김"), 2)

    def content_retry_prompt(self, problems: list[str]) -> str:
        return "사슬을 이어 다시 써라 : " + "; ".join(problems)


def _내용점검_rig(database, 응답들) -> Rig:
    rig = make_rig(database, engine_responses=응답들)
    rig.task.__class__ = 내용점검Task
    return rig


class Test내용점검과_1회_재작성:
    """A mechanically detectable defect gets one rewrite; if it survives, a warning header and audit go out."""

    def test_통과하면_재작성하지_않는다(self, database) -> None:
        rig = _내용점검_rig(database, [_ok_response("요약===상세===이어짐")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "점검을 통과하지 못했습니다" not in rig.publisher.posts[0][2]

    def test_끊긴_상세는_같은_세션으로_1회_다시_쓰게_한다(self, database) -> None:
        rig = _내용점검_rig(
            database, [_ok_response("요약===상세===끊김"), _ok_response("새요약===상세===이어짐")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        prompt, session, resume = rig.engine.calls[1]
        assert prompt == "사슬을 이어 다시 써라 : 끊김 1건"
        assert (session, resume) == ("s1", True)
        assert len(rig.engine.calls) == 2
        summary_post, detail_post = rig.publisher.posts
        assert "새요약" in summary_post[2]
        assert "점검을 통과하지 못했습니다" not in summary_post[2]
        assert detail_post[2] == "이어짐"
        assert [f["attempt"] for k, f in rig.audit.rows if k == "review"] == ["main", "content_retry"]

    def test_다시_써도_남으면_경고_머리말과_감사_기록을_남긴다(self, database) -> None:
        rig = _내용점검_rig(
            database, [_ok_response("요약===상세===끊김"), _ok_response("요약2===상세===끊김")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 2
        head = rig.publisher.posts[0][2]
        assert "점검을 통과하지 못했습니다.\n- 끊김 1건" in head
        # A rewrite that did not improve is not used.
        assert "요약2" not in head
        [(_, fields)] = [(k, f) for k, f in rig.audit.rows if k == "review_check_failed"]
        assert fields["review_kind"] == "fake_kind"
        assert fields["problems"] == ["끊김 1건"]
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_재작성이_더_나빠지면_원래_것을_올린다(self, database) -> None:
        rig = _내용점검_rig(
            database, [_ok_response("원요약===상세===끊김"), _ok_response("요약2===상세===끊김끊김")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert "원요약" in rig.publisher.posts[0][2]
        assert rig.publisher.posts[1][2] == "끊김"

    def test_세션_ID_가_없으면_재작성_없이_경고만_붙인다(self, database) -> None:
        rig = _내용점검_rig(
            database,
            [EngineResponse(ok=True, body="요약===상세===끊김", session_id=None,
                            model_actual=None, elapsed=1.0, turns=1, usage=None)],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "점검을 통과하지 못했습니다" in rig.publisher.posts[0][2]


_끊긴_5Why = (
    "## 5 Why\n| 단계 | 물음 | 답 | 근거 |\n|---|---|---|---|\n"
    "| Why 1 | 왜 답변이 틀렸나 | 답변이 틀렸다 | 대화록 |\n"
    "| Why 2 | 왜 날씨가 흐렸나 | 구름이 많았다 | 미확인 |\n"
    "| Why 3 | 왜 구름이 많았나 | 습도가 높았다 | 미확인 |\n\n## 근본원인\n알 수 없다.\n"
)


class 부검점검Task(FakeReviewTask):
    """Uses the real postmortem check rules and rejects a rewrite that dropped the section."""

    def content_problems(self, detail: str) -> list[str]:
        from slack_cli_agent.review.five_why import check_five_why

        return check_five_why(detail)

    def rewrite_rejected(self, rewrite: str, original: str) -> bool:
        from slack_cli_agent.review.five_why import five_why_dropped

        return five_why_dropped(rewrite, original)

    def content_retry_prompt(self, problems: list[str]) -> str:
        return "다시 써라"


class Test재작성본이_5Why_절을_지우는_경우:
    """A rewrite that drops or renames the `## 5 Why` section is rejected even with fewer problems."""

    def _run(self, database, 재작성_상세: str) -> Rig:
        rig = make_rig(
            database,
            engine_responses=[
                _ok_response("원요약===상세===" + _끊긴_5Why),
                _ok_response("새요약===상세===" + 재작성_상세),
            ],
        )
        rig.task.__class__ = 부검점검Task
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        return rig

    def _원본을_올렸는지_본다(self, rig: Rig) -> None:
        from slack_cli_agent.review.five_why import check_five_why

        원본_문제 = check_five_why(_끊긴_5Why)
        # The original needs more problems than the rewrite for the "fewer problems" path to apply.
        assert len(원본_문제) >= 2
        summary_post, detail_post = rig.publisher.posts
        assert "원요약" in summary_post[2]
        assert "새요약" not in summary_post[2]
        assert detail_post[2] == _끊긴_5Why.strip()
        assert "점검을 통과하지 못했습니다" in summary_post[2]
        assert "절이 없다" not in summary_post[2]
        failed = [f for k, f in rig.audit.rows if k == "review_check_failed"]
        assert [f["problems"] for f in failed] == [원본_문제]

    def test_절을_지우면_원본을_올린다(self, database) -> None:
        self._원본을_올렸는지_본다(self._run(database, "## 근본원인\n알 수 없다.\n"))

    def test_절_제목을_바꾸면_원본을_올린다(self, database) -> None:
        self._원본을_올렸는지_본다(
            self._run(database, _끊긴_5Why.replace("## 5 Why\n", "## 5 Why 분석\n", 1))
        )

    def test_제목만_남기고_표를_지우면_원본을_올린다(self, database) -> None:
        self._원본을_올렸는지_본다(
            self._run(database, "## 5 Why\n원인을 특정하지 못했다.\n\n## 근본원인\n알 수 없다.\n")
        )

    def test_Why_행을_줄이면_원본을_올린다(self, database) -> None:
        두_행 = _끊긴_5Why.replace("| Why 3 | 왜 구름이 많았나 | 습도가 높았다 | 미확인 |\n", "")
        self._원본을_올렸는지_본다(self._run(database, 두_행))


class Test점검_기록의_모델별_사용량:
    """Review records without usage dropped out of the per-model cost aggregation."""

    def test_usage_와_모델별_표와_세션을_남긴다(self, database) -> None:
        from slack_cli_agent.engine.base import ModelUsage, Usage
        response = EngineResponse(
            ok=True, body="요약===상세===상세내용", session_id="rs1", model_actual=None,
            elapsed=1.0, turns=1, usage=Usage(input_tokens=3, output_tokens=4),
            model_usage={"claude-opus-5-5": ModelUsage(output_tokens=4, cost_usd=0.5)},
        )
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(kind, fields)] = rig.audit.rows
        assert kind == "review"
        assert fields["model_usage"]["claude-opus-5-5"]["cost_usd"] == 0.5
        assert fields["usage"]["output_tokens"] == 4
        assert fields["session_id"] == "rs1"

    def test_표가_없으면_키를_안_넣는다(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(_, fields)] = rig.audit.rows
        assert "model_usage" not in fields
