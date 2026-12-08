"""Watch queue runner: how `WatchJobChecker` routes a due job's `run_check` response to done, abandon or recheck."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import NO_DETAIL, EngineResponse, FailureDetail
from slack_cli_agent.guard.watch import WATCH_DONE_TAG, WATCH_STILL_TAG, WATCH_SUPERSEDED_TAG
from slack_cli_agent.observability.audit import (
    WATCH_ABANDONED_KIND,
    WATCH_CHECKED_KIND,
    WATCH_FINISHED_KIND,
)
from slack_cli_agent.reliability.watchjobs import WatchJob, WatchJobQueue
from slack_cli_agent.reliability.watchresult import WatchOutcome
from slack_cli_agent.reliability.watchrunner import WatchJobChecker, watch_supersede_prompt
from slack_cli_agent.storage.database import Database


def 응답(
    *, ok: bool, body: str, failure_reason: str | None = None,
    failure_detail: FailureDetail = NO_DETAIL,
) -> EngineResponse:
    return EngineResponse(
        ok=ok, body=body, session_id=None, model_actual=None,
        elapsed=0.0, turns=None, usage=None, failure_reason=failure_reason,
        failure_detail=failure_detail,
    )


class 시계달린큐(WatchJobQueue):
    """Keeps the clock in a dict attribute so tests can advance time without overriding a real attribute."""

    def __init__(self, database: Database) -> None:
        self.시각 = {"값": 1000.0}
        super().__init__(database, now=lambda: self.시각["값"])


@pytest.fixture
def 큐(database: Database) -> 시계달린큐:
    return 시계달린큐(database)


@dataclass
class 가짜채널설정:
    rich: bool = False
    flat_reply: bool = False


class 가짜채널목록:
    def __init__(self, configs: dict[str, 가짜채널설정] | None = None) -> None:
        self._configs = configs or {}

    def get(self, channel_id: str) -> 가짜채널설정 | None:
        return self._configs.get(channel_id)


@dataclass
class 가짜발행:
    실패: bool = False
    게시내역: list[tuple[str, str, str, bool]] = field(default_factory=list)
    flat내역: list[bool] = field(default_factory=list)

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None:
        if self.실패:
            raise RuntimeError("발신 실패")
        self.게시내역.append((channel, thread_ts, text, rich))
        self.flat내역.append(flat)
        return "999.9"


@dataclass
class 가짜리액션:
    제거내역: list[tuple[str, str, str]] = field(default_factory=list)
    완료내역: list[tuple[str, str]] = field(default_factory=list)
    실패내역: list[tuple[str, str]] = field(default_factory=list)

    def remove(self, channel: str, ts: str, name: str) -> None:
        self.제거내역.append((channel, ts, name))

    def mark_done(self, channel: str, ts: str) -> None:
        self.완료내역.append((channel, ts))

    def mark_failed(self, channel: str, ts: str) -> None:
        self.실패내역.append((channel, ts))


def 설정(**overrides: Any) -> RuntimeSettings:
    return RuntimeSettings().override(overrides)


def 기록하고_응답(
    기록: list[Any], 응답값: EngineResponse
) -> Callable[[WatchJob, WatchOutcome], EngineResponse]:
    def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
        기록.append(job)
        return 응답값

    return run


def 체커(*, 큐, run_check, 발행=None, 채널목록=None, 설정값=None, 리액션=None, notify_owner=None,
        판정기=None, 감사=None, 스레드활동=None, run_supersede_check=None):
    return WatchJobChecker(
        queue=큐,
        run_check=run_check,
        results=판정기,
        publisher=발행 or 가짜발행(),
        channels=채널목록 or 가짜채널목록(),
        settings=설정값 or 설정(),
        reactions=리액션,
        notify_owner=notify_owner,
        audit=감사,
        thread_activity=스레드활동,
        run_supersede_check=run_supersede_check,
        now=lambda: 큐.시각["값"],
    )


@dataclass
class 가짜스레드활동:
    """Minimal `ThreadActivityPort` stub with fixed replied-since and transcript answers."""

    다시_말함: bool = True
    대화록: str = "본답변이 이미 결과를 말했습니다."
    받은인자: list[tuple[str, str, float]] = field(default_factory=list)

    def replied_since(self, channel: str, thread_ts: str, since: float) -> bool:
        self.받은인자.append((channel, thread_ts, since))
        return self.다시_말함

    def transcript_since(self, channel: str, thread_ts: str, since: float) -> str:
        return self.대화록


class Test완료처리:
    def test_완료태그가있으면게시하고큐에서완료로표시한다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]
        assert 큐.due(now=99999.0, min_gap=0.0) == []
        assert 큐.expired(now=99999.0, max_age=0.0) == []

    def test_게시한본문에완료태그문자열이남지않는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"결과 문구\n{WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert WATCH_DONE_TAG not in 발행.게시내역[0][2]

    def test_완료시완료표식하나로정리한다(self, 큐) -> None:
        """`_settle`, called by mark_done, already removes the watch marker, so this path must not remove it too."""
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            리액션=리액션,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 리액션.제거내역 == []
        assert 리액션.완료내역 == [("C1", "222.2")]

    def test_msg_ts가비어있으면리액션을건드리지않는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            리액션=리액션,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 리액션.제거내역 == []
        assert 리액션.완료내역 == []

    def test_리치채널이면게시가리치로나간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            발행=발행, 채널목록=가짜채널목록({"C1": 가짜채널설정(rich=True)}),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역[0][3] is True

    def test_flat채널이면감시보고가스레드없이나간다(self, 큐) -> None:
        # flat_reply channels post the main reply at channel top level, so the watch report goes there too.
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            발행=발행, 채널목록=가짜채널목록({"C1": 가짜채널설정(flat_reply=True)}),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.flat내역 == [True]

    def test_일반채널이면감시보고가스레드로나간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            발행=발행, 채널목록=가짜채널목록({"C1": 가짜채널설정()}),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.flat내역 == [False]

    def test_게시가예외를내도완료표시는된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        발행 = 가짜발행(실패=True)
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            발행=발행, 리액션=리액션,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 리액션.완료내역 == [("C1", "222.2")]
        assert 큐.due(now=99999.0, min_gap=0.0) == []


class Test빈완료보고:
    """A done tag with an empty body posted nothing while the job was still marked done."""

    def test_본문이_태그뿐이면_기본_문구로_올린다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "민감할 수 있는 감시 조건")
        발행 = 가짜발행()
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=WATCH_DONE_TAG), 발행=발행)
        큐.시각["값"] = 2000.0
        c.check_once()

        assert len(발행.게시내역) == 1
        본문 = 발행.게시내역[0][2]
        assert 본문.strip()
        # A condition can carry content pulled from linked threads or files, so the fallback text omits it.
        assert "민감할 수 있는 감시 조건" not in 본문

    def test_공백만_있어도_기본_문구로_올린다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"  \n {WATCH_DONE_TAG}\n "), 발행=발행)
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역[0][2].strip()

    def test_본문이_있으면_그대로_올린다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝났습니다 {WATCH_DONE_TAG}"), 발행=발행)
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역[0][2] == "끝났습니다"


class Test태그가둘다있을때:
    """When both tags arrive the done tag wins, and neither internal tag may remain in the posted body."""

    def test_두_태그가_다_지워진_본문이_올라간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"{WATCH_STILL_TAG} 끝났습니다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        본문 = 발행.게시내역[0][2]
        assert WATCH_DONE_TAG not in 본문
        assert WATCH_STILL_TAG not in 본문
        assert "끝났습니다" in 본문

    def test_모순된_응답이라는_것을_기록한다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"{WATCH_STILL_TAG}{WATCH_DONE_TAG}"),
        )
        큐.시각["값"] = 2000.0
        with caplog.at_level(logging.WARNING):
            c.check_once()
        기록 = [r.getMessage() for r in caplog.records]
        assert any("태그" in m and "모순" in m for m in 기록)
        # Warn only: falling back to pending would leave the watch never finishing.
        assert 큐.due(3000.0, 0.0) == []
        assert any("작업 1" in m and "확인 0회" in m for m in 기록)
        assert not any("배포 확인" in m for m in 기록)

    def test_완료_태그만_있으면_기록이_안_남는다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝 {WATCH_DONE_TAG}"))
        큐.시각["값"] = 2000.0
        with caplog.at_level(logging.WARNING):
            c.check_once()
        assert caplog.records == []


class Test미완료처리:
    def test_아직안끝났으면게시하지않고확인횟수만갱신한다(self, 큐) -> None:
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == []
        남은 = 큐.due(now=99999.0, min_gap=0.0)
        assert len(남은) == 1
        assert 남은[0].id == 작업_id
        assert 남은[0].checks == 1

    def test_엔진응답이실패해도예외없이확인횟수가갱신된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=False, body=""))
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 큐.due(now=99999.0, min_gap=0.0)[0].checks == 1

    def test_run_check가예외를내도다음건의확인이계속된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "실패할 건")
        큐.enqueue("C1", "111.2", "정상 확인될 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            if job.condition == "실패할 건":
                raise RuntimeError("엔진 오류")
            return 응답(ok=True, body=f"아직 {WATCH_STILL_TAG}")

        c = 체커(큐=큐, run_check=run_check)
        큐.시각["값"] = 2000.0
        c.check_once()

        남은 = {작업.condition: 작업.checks for 작업 in 큐.due(now=99999.0, min_gap=0.0)}
        assert 남은 == {"실패할 건": 1, "정상 확인될 건": 1}


class Test게시실패기록:
    def test_완료_보고_발송_실패에_작업_식별자가_남는다(self, 큐, caplog) -> None:
        """Without the job id the log cannot say which watch failed; the condition itself stays out of it."""
        큐.enqueue("C1", "111.1", "민감할 수 있는 감시 조건")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"끝 {WATCH_DONE_TAG}"),
            발행=가짜발행(실패=True),
        )
        큐.시각["값"] = 2000.0
        with caplog.at_level(logging.ERROR):
            c.check_once()
        기록 = [r.getMessage() for r in caplog.records]
        assert any("작업 1" in m and "C1" in m for m in 기록)
        assert not any("민감할 수 있는 감시 조건" in m for m in 기록)


class Test확인실패진단:
    """Logs must tell an engine failure from a missing tag without carrying the response body or condition."""

    def test_엔진실패는_원인과_작업식별자를_남긴다(self, 큐, caplog) -> None:
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=False, body="", failure_reason="timeout"))
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        기록 = "\n".join(r.getMessage() for r in caplog.records)
        assert "감시 확인 엔진 실패" in 기록
        assert "timeout" in 기록
        assert f"작업 {작업_id}" in 기록
        assert 큐.due(now=99999.0, min_gap=0.0)[0].checks == 1

    def test_엔진실패는_진단값도_남긴다(self, 큐, caplog) -> None:
        """The reason alone is not enough when the actual cause only shows up in the failure detail."""
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(
            ok=False, body="", failure_reason="nonzero_exit", failure_detail=FailureDetail(exit_code=137)))
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert "exit_code=137" in "\n".join(r.getMessage() for r in caplog.records)

    def test_태그누락은_엔진실패와_다른_문구로_남는다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="그냥 답했다"))
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        기록 = "\n".join(r.getMessage() for r in caplog.records)
        assert "감시 확인 태그 누락" in 기록
        assert "감시 확인 엔진 실패" not in 기록

    def test_응답본문과_감시조건은_로그에_안_남는다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "xoxb-비밀토큰-조건")
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="xoxb-비밀토큰-본문"))
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        기록 = "\n".join(r.getMessage() for r in caplog.records)
        assert "비밀토큰" not in 기록

    def test_엔진실패_경로에서도_응답본문이_로그에_안_남는다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=False, body="xoxb-비밀토큰-본문", failure_reason="timeout"),
        )
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert "비밀토큰" not in "\n".join(r.getMessage() for r in caplog.records)

    def test_정상완료와_진행중에는_경고가_안_남는다(self, 큐, caplog) -> None:
        큐.enqueue("C1", "111.1", "끝난 건")
        큐.enqueue("C1", "111.2", "진행중인 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            태그 = WATCH_DONE_TAG if job.condition == "끝난 건" else WATCH_STILL_TAG
            return 응답(ok=True, body=f"보고 {태그}")

        c = 체커(큐=큐, run_check=run_check, 발행=가짜발행())
        큐.시각["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert [r.getMessage() for r in caplog.records] == []

    def test_run_check_예외는_작업식별자와_추적을_남긴다(self, 큐, caplog) -> None:
        작업_id = 큐.enqueue("C1", "111.1", "터지는 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            raise RuntimeError("엔진 오류")

        c = 체커(큐=큐, run_check=run_check)
        큐.시각["값"] = 2000.0
        with caplog.at_level("ERROR"):
            c.check_once()

        assert any(f"작업 {작업_id}" in r.getMessage() for r in caplog.records)
        assert any(r.exc_info is not None for r in caplog.records)


class Test포기처리:
    def test_포기대상은소유자통지가나가고완료로표시된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "오래된 건")
        통지내역: list[str] = []
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            notify_owner=통지내역.append,
            설정값=설정(watch_job_max_age_sec=500.0),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert len(통지내역) == 1
        assert "오래된 건" in 통지내역[0]
        assert 큐.due(now=99999.0, min_gap=0.0) == []
        assert 큐.expired(now=99999.0, max_age=0.0) == []

    def test_notify_owner가없어도포기대상이완료로표시된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "오래된 건")
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            설정값=설정(watch_job_max_age_sec=500.0),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 큐.due(now=99999.0, min_gap=0.0) == []
        assert 큐.expired(now=99999.0, max_age=0.0) == []

    def test_같은회차에서포기처리한건에는엔진을부르지않는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "오래된 건")
        불린횟수 = {"값": 0}

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            불린횟수["값"] += 1
            return 응답(ok=True, body=f"아직 {WATCH_STILL_TAG}")

        c = 체커(
            큐=큐, run_check=run_check,
            설정값=설정(watch_job_max_age_sec=500.0, watch_job_min_gap_sec=0.0),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 불린횟수["값"] == 0


class 고정판정기:
    """Returns an outcome directly so a test needs no result file layout."""

    def __init__(self, outcome) -> None:
        self._outcome = outcome
        self.받은인자: list[str] = []

    def read(self, run_id: str):
        self.받은인자.append(run_id)
        return self._outcome


class Test결과파일로_완료를_가른다:
    """Completion comes from the result outcome, not only from the model attaching a done tag."""

    def _호출기록(self):
        호출: list[Any] = []

        def run_check(job, outcome):
            호출.append((job, outcome))
            return 응답(ok=True, body="결과 문구")

        return 호출, run_check

    def test_진행_중이면_엔진을_안_부른다(self, 큐) -> None:
        """One check is one engine call, and there is nothing to ask while the job still runs."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        호출, run_check = self._호출기록()
        c = 체커(큐=큐, run_check=run_check, 판정기=고정판정기(WatchOutcome.RUNNING))
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 호출 == []
        # checks counts engine calls; counting skipped ones would burn the check limit on running jobs.
        assert [작업.checks for 작업 in 큐.due(now=99999.0, min_gap=0.0)] == [0]

    def test_성공으로_끝났으면_태그가_없어도_완료다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="배포됐습니다"),
            발행=발행, 판정기=고정판정기(WatchOutcome.SUCCEEDED),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]
        assert 큐.due(now=99999.0, min_gap=0.0) == []

    def test_실패로_끝났어도_완료다(self, 큐) -> None:
        """Failure is terminal; rechecking would keep calling the engine up to the check limit."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="실패했습니다"),
            발행=발행, 판정기=고정판정기(WatchOutcome.FAILED),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "실패했습니다", True)]
        assert 큐.due(now=99999.0, min_gap=0.0) == []

    def test_판정_결과를_확인턴에_넘긴다(self, 큐) -> None:
        """Success and failure report differently, so the check turn has to know which one it is."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        호출, run_check = self._호출기록()
        c = 체커(큐=큐, run_check=run_check, 판정기=고정판정기(WatchOutcome.FAILED))
        큐.시각["값"] = 2000.0
        c.check_once()

        assert [결과 for _작업, 결과 in 호출] == [WatchOutcome.FAILED]

    def test_판정_불가면_예전대로_태그로_가른다(self, 큐) -> None:
        """Jobs enqueued before this column existed have no result file to read."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="아직입니다 " + WATCH_STILL_TAG),
            발행=발행, 판정기=고정판정기(WatchOutcome.UNKNOWN),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == []
        assert [작업.checks for 작업 in 큐.due(now=99999.0, min_gap=0.0)] == [1]

    def test_판정기가_없으면_예전대로_돈다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"끝 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "끝", True)]


class Test종료_상태가_포기보다_앞선다:
    """Abandoning first would drop the completion report of a job that had already finished."""

    def test_만료_시각이_지나도_끝난_건은_보고한다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="배포됐습니다"),
            발행=발행, 판정기=고정판정기(WatchOutcome.SUCCEEDED),
            설정값=설정(watch_job_max_age_sec=10.0), notify_owner=통지.append,
        )
        큐.시각["값"] = 99999.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]
        assert 통지 == []

    def test_아직_안_끝난_건은_예전대로_포기한다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="무시"),
            판정기=고정판정기(WatchOutcome.RUNNING),
            설정값=설정(watch_job_max_age_sec=10.0), notify_owner=통지.append,
        )
        큐.시각["값"] = 99999.0
        c.check_once()

        assert len(통지) == 1
        assert 큐.due(now=99999.0, min_gap=0.0) == []


class Test실패로_끝난_건의_기본_보고:
    """An empty report falling back to "finished" would read like success."""

    def test_보고가_비면_실패였다고_쓴다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="   "),
            발행=발행, 판정기=고정판정기(WatchOutcome.FAILED),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        본문 = 발행.게시내역[0][2]
        assert "실패" in 본문


class Test실제_결과_파일로_판정한다:
    """A stub reader would hide a swapped argument order between reader and checker, so use a real file."""

    def test_표식이_찍힌_파일이_있으면_태그_없이_완료된다(self, 큐, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchResultReader

        결과 = tmp_path / ".watch-out"
        결과.mkdir()
        (결과 / "r1.out").write_text("다 됐다\n__SCA_WATCH_EXIT__=0\n", encoding="utf-8")
        큐.enqueue("C1", "111.1", "배포 확인", workdir=str(tmp_path), run_id="r1")
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="배포됐습니다"),
            발행=발행, 판정기=WatchResultReader(결과),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]

    def test_표식이_없으면_엔진을_안_부른다(self, 큐, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchResultReader

        결과 = tmp_path / ".watch-out"
        결과.mkdir()
        (결과 / "r1.out").write_text("진행 중\n", encoding="utf-8")
        큐.enqueue("C1", "111.1", "배포 확인", workdir=str(tmp_path), run_id="r1")
        호출: list[Any] = []
        c = 체커(
            큐=큐,
            run_check=기록하고_응답(호출, 응답(ok=True, body="x")),
            판정기=WatchResultReader(결과),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 호출 == []


class Test포기한_건의_표식:
    """Abandon notifies only the owner, so a leftover watch marker would make the channel think it is still live."""

    def test_실패_표식_하나로_정리한다(self, 큐) -> None:
        """ReactionMarker.remove swallows Slack errors, so a separate removal can leave both markers on."""
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="무시"),
            리액션=리액션, 설정값=설정(watch_job_max_age_sec=10.0),
            notify_owner=lambda 본문: None,
        )
        큐.시각["값"] = 99999.0
        c.check_once()

        assert 리액션.제거내역 == []
        assert 리액션.실패내역 == [("C1", "222.2")]
        assert 리액션.완료내역 == []

    def test_표식_대상_메시지가_없으면_아무것도_안_한다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="무시"),
            리액션=리액션, 설정값=설정(watch_job_max_age_sec=10.0),
            notify_owner=lambda 본문: None,
        )
        큐.시각["값"] = 99999.0
        c.check_once()

        assert 리액션.제거내역 == []
        assert 리액션.실패내역 == []

    def test_리액션이_터져도_한_번만_알린다(self, 큐) -> None:
        """Closing the queue precedes marking; reversed, an exception skips the close and the abandon repeats."""
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        class 터지는리액션(가짜리액션):
            def mark_failed(self, channel: str, ts: str) -> None:
                raise RuntimeError("리액션 실패")

        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="무시"),
            리액션=터지는리액션(), 설정값=설정(watch_job_max_age_sec=10.0),
            notify_owner=통지.append,
        )
        큐.시각["값"] = 99999.0
        c.check_once()
        c.check_once()

        assert len(통지) == 1
        assert 큐.due(now=99999.0, min_gap=0.0) == []


class Test완료_경로의_리액션_장애:
    """The queue must close even when marker cleanup raises, or the next round reposts the same report."""

    def test_완료_표식이_터져도_보고가_한_번만_나간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        class 터지는리액션(가짜리액션):
            def mark_done(self, channel: str, ts: str) -> None:
                raise RuntimeError("리액션 실패")

        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            리액션=터지는리액션(), 발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        c.check_once()

        assert len(발행.게시내역) == 1
        assert 큐.due(now=99999.0, min_gap=0.0) == []


class Test큐를_먼저_닫는다:
    """Order is pinned on its own: `except Exception` misses BaseException and cleanup may gain another call."""

    def _표식시점의_큐상태(self, 큐, *, 포기: bool) -> list:
        기록: list = []

        class 엿보는리액션(가짜리액션):
            def mark_done(그, channel: str, ts: str) -> None:
                기록.append(큐.due(now=99999.0, min_gap=0.0))
                super().mark_done(channel, ts)

            def mark_failed(그, channel: str, ts: str) -> None:
                기록.append(큐.due(now=99999.0, min_gap=0.0))
                super().mark_failed(channel, ts)

        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            리액션=엿보는리액션(),
            설정값=설정(watch_job_max_age_sec=10.0) if 포기 else None,
            notify_owner=(lambda 본문: None) if 포기 else None,
        )
        큐.시각["값"] = 99999.0 if 포기 else 2000.0
        c.check_once()
        return 기록

    def test_완료_경로는_표식_전에_큐가_닫혀_있다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert self._표식시점의_큐상태(큐, 포기=False) == [[]]

    def test_포기_경로는_표식_전에_큐가_닫혀_있다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert self._표식시점의_큐상태(큐, 포기=True) == [[]]


class 가짜감사:
    def __init__(self) -> None:
        self.기록: list[tuple[str, dict[str, Any]]] = []

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        self.기록.append((kind, {"channel": channel, "thread_ts": thread_ts, **fields}))


class 터지는감사:
    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        raise RuntimeError("기록 실패")


class Test감시실행기록:
    """checks and last_run are state only, so a run left no trace; the condition and body stay out of the record."""

    def test_확인_한_회차가_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}"),
            감사=감사,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        종류 = [kind for kind, _ in 감사.기록]
        assert WATCH_CHECKED_KIND in 종류
        기록 = dict(감사.기록)[WATCH_CHECKED_KIND]
        assert 기록["watch_job_id"] == 1
        assert 기록["ok"] is True
        assert 기록["channel"] == "C1"

    def test_기록에_조건과_본문을_안_담는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "비밀조건입니다", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"비밀본문입니다 {WATCH_STILL_TAG}"),
            감사=감사,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        적힌것 = str(감사.기록)
        assert "비밀조건입니다" not in 적힌것
        assert "비밀본문입니다" not in 적힌것

    def test_완료가_별도_종류로_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            감사=감사,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert WATCH_FINISHED_KIND in [kind for kind, _ in 감사.기록]

    def test_포기가_별도_종류로_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="안 불린다"),
            설정값=설정(watch_job_max_age_sec=10.0), 감사=감사,
        )
        큐.시각["값"] = 9999.0
        c.check_once()

        기록 = dict(감사.기록)
        assert WATCH_ABANDONED_KIND in 기록
        assert 기록[WATCH_ABANDONED_KIND]["watch_job_id"] == 1

    def test_엔진_예외는_종류만_남기고_메시지를_안_남긴다(self, 큐) -> None:
        def 터진다(job, outcome):
            raise RuntimeError("비밀예외메시지")

        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(큐=큐, run_check=터진다, 감사=감사)
        큐.시각["값"] = 2000.0
        c.check_once()

        기록 = dict(감사.기록)[WATCH_CHECKED_KIND]
        assert 기록["exception_type"] == "RuntimeError"
        assert "비밀예외메시지" not in str(감사.기록)
        assert 기록["ok"] is False

    def test_기록이_실패해도_감시는_계속_돈다(self, 큐) -> None:
        """An already finished watch must not be lost because the audit write failed."""
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행, 감사=터지는감사(),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역
        assert 큐.due(3000.0, 0.0) == []

    def test_감사를_안_주면_그대로_돈다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역


class Test보고재발송:
    """Job completion and report delivery are separate; one marker for both loses the report when sending fails."""

    def test_발송이_실패하면_보고를_남긴다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            발행=가짜발행(실패=True),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        남은보고 = 큐.pending_reports()
        assert [(r.channel, r.thread_ts) for r in 남은보고] == [("C1", "111.1")]
        assert "배포 끝났다" in 남은보고[0].body

    def test_다음_회차에_그_보고만_다시_보낸다(self, 큐: 시계달린큐) -> None:
        """No second engine call: the check is already done and only delivery is left."""
        큐.enqueue("C1", "111.1", "배포 확인")
        호출: list[Any] = []
        발행 = 가짜발행(실패=True)
        c = 체커(
            큐=큐,
            run_check=기록하고_응답(호출, 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}")),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        assert len(호출) == 1

        발행.실패 = False
        큐.시각["값"] = 3000.0
        c.check_once()

        assert len(호출) == 1
        assert [(게시[0], 게시[1]) for 게시 in 발행.게시내역] == [("C1", "111.1")]
        assert "배포 끝났다" in 발행.게시내역[0][2]

    def test_보내고_나면_다시_안_보낸다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행(실패=True)
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        발행.실패 = False
        큐.시각["값"] = 3000.0
        c.check_once()
        큐.시각["값"] = 4000.0
        c.check_once()

        assert len(발행.게시내역) == 1
        assert 큐.pending_reports() == []

    def test_재발송도_실패하면_그대로_남는다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            발행=가짜발행(실패=True),
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        큐.시각["값"] = 3000.0
        c.check_once()

        assert len(큐.pending_reports()) == 1

    def test_발송에_성공하면_남기지_않는다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 큐.pending_reports() == []

    def test_채널의_rich_설정을_재발송에도_그대로_쓴다(self, 큐: 시계달린큐) -> None:
        """A plain-text resend would make the same report look different between rounds."""
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행(실패=True)
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            발행=발행, 채널목록=가짜채널목록({"C1": 가짜채널설정(rich=True)}),
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        발행.실패 = False
        큐.시각["값"] = 3000.0
        c.check_once()

        assert 발행.게시내역[0][3] is True


class Test안_띄운_감시는_확인을_돌린다:
    """RUNNING skips the engine call, but a condition watch with no background job must still be checked."""

    def test_NOT_LAUNCHED면_엔진_확인을_돌린다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "커밋이 생겼는지 본다", workdir="/w", run_id="r1")
        호출: list[tuple[object, object]] = []

        def run_check(job, outcome):
            호출.append((job.id, outcome))
            return 응답(ok=True, body="아직입니다")

        c = 체커(큐=큐, run_check=run_check, 판정기=고정판정기(WatchOutcome.NOT_LAUNCHED))
        큐.시각["값"] = 2000.0
        c.check_once()

        assert [결과 for _작업, 결과 in 호출] == [WatchOutcome.NOT_LAUNCHED]
        assert [작업.checks for 작업 in 큐.due(now=99999.0, min_gap=0.0)] == [1]


class Test확인_횟수_상한을_건다:
    """check_once did not pass max_checks to due and expired, so a watch kept calling the engine unbounded."""

    def test_상한에_닿으면_더_안_묻는다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "커밋 확인", workdir="/w", run_id="r1")
        호출: list[object] = []

        def run_check(job, outcome):
            호출.append(job.id)
            return 응답(ok=True, body="아직")

        c = 체커(
            큐=큐,
            run_check=run_check,
            판정기=고정판정기(WatchOutcome.NOT_LAUNCHED),
            설정값=설정(watch_job_max_checks=2, watch_job_max_age_sec=99999.0),
            notify_owner=lambda _텍스트: None,
        )
        for 회차 in range(4):
            큐.시각["값"] = 2000.0 + 회차 * 1000
            c.check_once()

        assert len(호출) == 2

    def test_상한에_닿은_건은_포기_보고를_낸다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "커밋 확인", workdir="/w", run_id="r1")
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="아직"),
            판정기=고정판정기(WatchOutcome.NOT_LAUNCHED),
            설정값=설정(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            notify_owner=통지.append,
        )
        for 회차 in range(3):
            큐.시각["값"] = 2000.0 + 회차 * 1000
            c.check_once()

        assert len(통지) == 1
        assert 큐.due(now=99999.0, min_gap=0.0) == []


class Test상한에_닿은_뒤_끝난_일도_보고된다:
    """Capping only in due drops the report of a job already finished and leaves it open in the queue forever."""

    def test_종료상태면_상한에_닿아도_완료_보고를_낸다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        통지: list[str] = []
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body="끝났습니다"),
            발행=발행,
            판정기=고정판정기(WatchOutcome.SUCCEEDED),
            설정값=설정(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
            notify_owner=통지.append,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "끝났습니다", True)]
        assert 통지 == []
        assert 큐.expired(now=99999.0, max_age=0.0) == []

    def test_같은_회차에_확인이_두_번_돌지_않는다(self, 큐) -> None:
        """A job checked in the expired pass must be marked handled, or due calls the engine again this round."""
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        호출: list[int] = []

        def run_check(job, outcome):
            호출.append(job.id)
            return 응답(ok=False, body="", failure_reason="보고 생성 실패")

        c = 체커(
            큐=큐,
            run_check=run_check,
            판정기=고정판정기(WatchOutcome.SUCCEEDED),
            설정값=설정(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert len(호출) == 1


class Test포기_사유를_가른다:
    """expired returns age and count overruns in one list, so without a reason a count stop reads as a timeout."""

    def test_횟수_상한은_그렇게_보고한다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        통지: list[str] = []
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body="아직"),
            판정기=고정판정기(WatchOutcome.NOT_LAUNCHED),
            설정값=설정(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            notify_owner=통지.append,
        )
        for 회차 in range(3):
            큐.시각["값"] = 2000.0 + 회차 * 1000
            c.check_once()

        assert len(통지) == 1
        assert "하루" not in 통지[0]
        assert "확인 횟수 상한" in 통지[0]

    def test_시간_상한은_실제_경과로_보고한다(self, 큐) -> None:
        """The limit is configurable, so a hard-coded "a day" would be false under other settings."""
        큐.enqueue("C1", "111.1", "배포 확인")
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="안 불린다"),
            설정값=설정(watch_job_max_age_sec=10.0), notify_owner=통지.append,
        )
        큐.시각["값"] = 1000.0 + 2 * 3600
        c.check_once()

        assert len(통지) == 1
        assert "2시간 넘게 못 끝낸" in 통지[0]

    def test_기본_상한이면_문구가_원본과_같은_뜻이다(self, 큐) -> None:
        """At the default limit the elapsed text has to mean the same as the original "over a day"."""
        큐.enqueue("C1", "111.1", "배포 확인")
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="안 불린다"),
            설정값=설정(watch_job_max_checks=99999), notify_owner=통지.append,
        )
        큐.시각["값"] = 1000.0 + 25 * 3600
        c.check_once()

        assert "25시간 넘게 못 끝낸" in 통지[0]

    def test_상한이_0이면_횟수가_사유다(self, 큐) -> None:
        """A limit of 0 runs no check at all, so reporting a timeout would name the wrong limit."""
        큐.enqueue("C1", "111.1", "배포 확인")
        통지: list[str] = []
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="안 불린다"),
            설정값=설정(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
            notify_owner=통지.append,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert len(통지) == 1
        assert "확인 횟수 상한" in 통지[0]

    def test_둘_다_넘겼으면_횟수를_쓴다(self, 큐) -> None:
        """A policy choice: the record cannot tell which limit was hit first."""
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        통지: list[str] = []
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body="아직"),
            판정기=고정판정기(WatchOutcome.NOT_LAUNCHED),
            설정값=설정(watch_job_max_checks=1, watch_job_max_age_sec=1500.0),
            notify_owner=통지.append,
        )
        for 회차 in range(3):
            큐.시각["값"] = 2000.0 + 회차 * 1000
            c.check_once()

        assert "확인 횟수 상한" in 통지[0]

    def test_감사_기록에_사유가_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body="아직"),
            판정기=고정판정기(WatchOutcome.NOT_LAUNCHED),
            설정값=설정(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            감사=감사,
        )
        for 회차 in range(3):
            큐.시각["값"] = 2000.0 + 회차 * 1000
            c.check_once()

        기록 = dict(감사.기록)
        assert 기록[WATCH_ABANDONED_KIND]["reason"] == "max_checks"

    def test_시간_초과_기록의_사유도_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        감사 = 가짜감사()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body="안 불린다"),
            설정값=설정(watch_job_max_age_sec=10.0), 감사=감사,
        )
        큐.시각["값"] = 9999.0
        c.check_once()

        assert dict(감사.기록)[WATCH_ABANDONED_KIND]["reason"] == "max_age"

    @pytest.mark.parametrize(
        "경과, 기대",
        [(90000.0, "25시간"), (5400.0, "1시간"), (600.0, "10분"), (30.0, "30초")],
    )
    def test_경과는_단위를_바꿔_읽힌다(self, 경과: float, 기대: str) -> None:
        from slack_cli_agent.reliability.watchrunner import _elapsed_text

        assert _elapsed_text(경과) == 기대


class Test감시_기록의_모델_칸:
    """The actual model was written into the asked-model field, leaving the model column empty."""

    def _기록(self, 큐, 응답값):
        감사 = 가짜감사()
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답값, 감사=감사)
        큐.시각["값"] = 2000.0
        c.check_once()
        return dict(감사.기록)[WATCH_CHECKED_KIND]

    def test_요청한_모델이_model_칸에_들어간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        응답값 = 응답(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        기록 = self._기록(큐, replace(응답값, model_asked="gpt-5.6-luna"))
        assert 기록["model"] == "gpt-5.6-luna"

    def test_실제로_돈_모델은_따로_들어간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        응답값 = 응답(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        기록 = self._기록(
            큐, replace(응답값, model_asked="claude-opus-5", model_actual="claude-haiku-4-5"),
        )
        assert 기록["model"] == "claude-opus-5"
        assert 기록["model_actual"] == "claude-haiku-4-5"

    def test_모르면_실제_칸을_안_넣는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        응답값 = 응답(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        기록 = self._기록(큐, replace(응답값, model_asked="claude-opus-5"))
        assert "model_actual" not in 기록


class TestWatchSupersedePrompt:
    def test_설명_대화록_초안을_모두_담는다(self) -> None:
        prompt = watch_supersede_prompt("배포 확인", "대화 내용", "완료 보고 초안")
        assert "배포 확인" in prompt
        assert "대화 내용" in prompt
        assert "완료 보고 초안" in prompt
        assert WATCH_SUPERSEDED_TAG in prompt
        assert WATCH_DONE_TAG in prompt


class Test발송직전_중복_판정:
    """Right before posting, `_finish` rechecks whether the main reply already said the same result."""

    def test_본답변이_이미_말했으면_보고를_올리지_않는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        발행 = 가짜발행()
        스레드활동 = 가짜스레드활동(다시_말함=True)
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행,
            스레드활동=스레드활동,
            run_supersede_check=lambda job, transcript, draft: 응답(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == []
        assert 큐.due(now=99999.0, min_gap=0.0) == []
        assert 큐.expired(now=99999.0, max_age=0.0) == []

    def test_본답변이_말한적_없으면_평소대로_올린다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        스레드활동 = 가짜스레드활동(다시_말함=False)
        불린판정 = {"값": False}

        def run_supersede_check(job, transcript, draft):
            불린판정["값"] = True
            return 응답(ok=True, body=WATCH_SUPERSEDED_TAG)

        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행, 스레드활동=스레드활동, run_supersede_check=run_supersede_check,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]
        # No recheck runs at all: with no main reply there is nothing to compare against.
        assert 불린판정["값"] is False

    def test_재확인에서_완료라고_하면_평소대로_올린다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행, 스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=lambda job, transcript, draft: 응답(ok=True, body=WATCH_DONE_TAG),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]

    def test_재확인_호출이_실패해도_보고는_나간다(self, 큐) -> None:
        """Losing the recheck is better than losing the report over a rare duplicate."""
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()

        def 터지는_재확인(job, transcript, draft):
            raise RuntimeError("재확인 엔진 오류")

        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행, 스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=터지는_재확인,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]

    def test_재확인_엔진_응답이_실패여도_보고는_나간다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행, 스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=lambda job, transcript, draft: 응답(ok=False, body=""),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]

    def test_콜라보레이터가_없으면_재확인_없이_평소대로_돈다(self, 큐) -> None:
        """Missing either thread_activity or run_supersede_check skips the whole recheck."""
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = 가짜발행()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == [("C1", "111.1", "배포됐습니다", True)]

    def test_교체된_건도_완료로_표시되고_표식도_정리된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            리액션=리액션, 스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=lambda job, transcript, draft: 응답(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 리액션.완료내역 == [("C1", "222.2")]
        assert 큐.due(now=99999.0, min_gap=0.0) == []

    def test_교체는_감사에_superseded로_남는다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            감사=감사, 스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=lambda job, transcript, draft: 응답(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        기록 = dict(감사.기록)
        assert 기록[WATCH_FINISHED_KIND]["superseded"] is True

    def test_등록_뒤_대화록을_재확인_프롬프트에_넘긴다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        스레드활동 = 가짜스레드활동(다시_말함=True, 대화록="등록 뒤 오간 말")
        받은_대화록 = []

        def run_supersede_check(job, transcript, draft):
            받은_대화록.append(transcript)
            return 응답(ok=True, body=WATCH_DONE_TAG)

        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            스레드활동=스레드활동, run_supersede_check=run_supersede_check,
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 받은_대화록 == ["등록 뒤 오간 말"]

    def test_결과파일로_끝난_경로에도_재확인이_걸린다(self, 큐) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        큐.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        발행 = 가짜발행()
        고정판정기값 = 고정판정기(WatchOutcome.SUCCEEDED)
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body="배포됐습니다"),
            발행=발행, 판정기=고정판정기값,
            스레드활동=가짜스레드활동(다시_말함=True),
            run_supersede_check=lambda job, transcript, draft: 응답(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        큐.시각["값"] = 2000.0
        c.check_once()

        assert 발행.게시내역 == []


class Test같은_스레드_감시_완료_계약:
    """An earlier watch covering only part of a thread's conditions finished alone and reported completion."""

    조건25 = "구치파치 재기동 확인 : bot.pid 값 변경, apply-request 소멸, claude_account taeil.kim"
    조건26 = "이전 worker 34667, 42173 종료를 ps 로 확인"

    def test_뒤에_등록한_조건_감시가_앞_조건을_물려받는다(self, 큐: 시계달린큐) -> None:
        첫 = 큐.enqueue("C1", "100.1", self.조건25, msg_ts="100.2")
        큐.시각["값"] += 109
        둘 = 큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3")
        열린 = 큐.due(큐.시각["값"] + 10_000, 0)
        assert [j.id for j in 열린] == [둘]
        assert 첫 != 둘
        assert self.조건25 in 열린[0].condition
        assert self.조건26 in 열린[0].condition

    def test_앞_조건만_충족돼도_완료_보고가_나가지_않는다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "100.1", self.조건25, msg_ts="100.2")
        큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3")
        발행 = 가짜발행()
        본조건: list[str] = []

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            본조건.append(job.condition)
            return 응답(ok=True, body=WATCH_STILL_TAG)

        큐.시각["값"] += 10_000
        체커(큐=큐, run_check=run, 발행=발행).check_once()
        assert 발행.게시내역 == []
        assert len(본조건) == 1

    def test_뒤_감시가_열려_있으면_앞_감시는_조용히_닫힌다(
        self, 큐: 시계달린큐, database: Database,
    ) -> None:
        # Builds the pre-merge case of two rows left open by an older version.
        앞 = 큐.enqueue("C1", "100.1", self.조건25, msg_ts="100.2")
        with database.connect() as 연결:
            연결.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, last_run, "
                "done, msg_ts, checks, trust_level, extra, workdir, run_id, due_at) "
                "VALUES ('C1', '100.1', ?, 1001, NULL, 0, '100.3', 0, 0, '', '', '', NULL)",
                (self.조건26,),
            )
        감사 = 가짜감사()
        발행 = 가짜발행()

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            if job.id == 앞:
                return 응답(ok=True, body="재기동을 확인했습니다 " + WATCH_DONE_TAG)
            return 응답(ok=True, body=WATCH_STILL_TAG)

        큐.시각["값"] += 10_000
        체커(큐=큐, run_check=run, 발행=발행, 감사=감사).check_once()
        assert 발행.게시내역 == []
        남은 = 큐.due(큐.시각["값"] + 10_000, 0)
        assert [j.condition for j in 남은] == [self.조건26]
        assert any(r[0] == WATCH_FINISHED_KIND and r[1].get("deferred_to") for r in 감사.기록)

    def test_합쳐진_감시가_전부_충족되면_한_번만_보고한다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "100.1", self.조건25, msg_ts="100.2")
        큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3")
        발행 = 가짜발행()
        큐.시각["값"] += 10_000
        체커(
            큐=큐, 발행=발행,
            run_check=기록하고_응답([], 응답(ok=True, body="모두 확인했습니다 " + WATCH_DONE_TAG)),
        ).check_once()
        assert len(발행.게시내역) == 1
        assert 큐.due(큐.시각["값"] + 10_000, 0) == []

    def test_결과_파일_감시는_합치지_않는다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "100.1", "배치 A", msg_ts="100.2", run_id="aaa")
        큐.enqueue("C1", "100.1", "배치 B", msg_ts="100.3", run_id="bbb")
        assert len(큐.due(큐.시각["값"] + 10_000, 0)) == 2

    def test_대상이_다른_뒤_감시는_앞_감시_보고를_막지_않는다(self, 큐: 시계달린큐) -> None:
        큐.enqueue("C1", "100.1", "dag_id=ingest_orders_daily run 확인", msg_ts="100.2")
        큐.enqueue("C1", "100.1", "dag_id=billing_export_weekly run 확인", msg_ts="100.3")
        발행 = 가짜발행()

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            if "ingest" in job.condition:
                return 응답(ok=True, body="ingest 끝났습니다 " + WATCH_DONE_TAG)
            return 응답(ok=True, body=WATCH_STILL_TAG)

        큐.시각["값"] += 10_000
        체커(큐=큐, run_check=run, 발행=발행).check_once()
        assert len(발행.게시내역) == 1

    def test_확인_지시문이_조건별_직접_확인을_요구한다(self) -> None:
        from slack_cli_agent.reliability.watchrunner import watch_check_prompt

        지시 = watch_check_prompt("재기동")
        assert "이전 프로세스가 종료" in 지시
        assert "조회는 됐지만 조건이 아직 충족되지 않았을 때만 끝나지 않은 것" in 지시

    def test_권한이_다른_앞_감시는_합치지_않는다(self, 큐: 시계달린큐) -> None:
        # A check turn runs at the row's trust, so merging a general condition into an owner row escalates it.
        from slack_cli_agent.auth.principal import TrustLevel

        큐.enqueue("C1", "100.1", self.조건25, msg_ts="100.2", trust=TrustLevel.GENERAL)
        큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3", trust=TrustLevel.OWNER)
        열린 = 큐.due(큐.시각["값"] + 10_000, 0)
        assert len(열린) == 2
        소유자행 = next(j for j in 열린 if j.trust is TrustLevel.OWNER)
        assert self.조건25 not in 소유자행.condition
        assert 큐.open_siblings(next(j for j in 열린 if j.trust is TrustLevel.GENERAL)) == []

    def test_같은_메시지_재실행은_다른_감시를_닫지_않는다(
        self, 큐: 시계달린큐, database: Database,
    ) -> None:
        둘 = 큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3")
        with database.connect() as 연결:
            연결.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, last_run, "
                "done, msg_ts, checks, trust_level, extra, workdir, run_id, due_at) "
                "VALUES ('C1', '100.1', ?, 1001, NULL, 0, '100.9', 0, 0, '', '', '', NULL)",
                (self.조건25,),
            )
        assert 큐.enqueue("C1", "100.1", self.조건26, msg_ts="100.3") == 둘
        assert len(큐.due(큐.시각["값"] + 10_000, 0)) == 2


class Test감시_기록의_모델별_사용량:
    """A watch check is an engine call too, so it has to show up in per-model usage."""

    def test_모델별_표와_세션을_남긴다(self, 큐) -> None:
        from slack_cli_agent.engine.base import ModelUsage
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        응답값 = replace(
            응답(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}"), session_id="ws1",
            model_usage={"claude-haiku-4-5": ModelUsage(output_tokens=9, cost_usd=0.002)},
        )
        감사 = 가짜감사()
        c = 체커(큐=큐, run_check=lambda job, outcome: 응답값, 감사=감사)
        큐.시각["값"] = 2000.0
        c.check_once()
        기록 = dict(감사.기록)[WATCH_CHECKED_KIND]
        assert 기록["model_usage"]["claude-haiku-4-5"]["output_tokens"] == 9
        assert 기록["session_id"] == "ws1"

    def test_중복_판정_호출의_사용량도_따로_남긴다(self, 큐) -> None:
        """The supersede call has no result row of its own, so it was missing from usage totals."""
        from slack_cli_agent.engine.base import ModelUsage
        from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        판정 = replace(
            응답(ok=True, body=WATCH_SUPERSEDED_TAG), session_id="v1",
            model_usage={"claude-haiku-4-5": ModelUsage(output_tokens=3, cost_usd=0.001)},
        )
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            스레드활동=가짜스레드활동(다시_말함=True), 감사=감사,
            run_supersede_check=lambda job, transcript, draft: 판정,
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        [기록] = [f for k, f in 감사.기록 if k == ENGINE_SPEND_KIND]
        assert 기록["purpose"] == "watch_supersede_check"
        assert 기록["model_usage"]["claude-haiku-4-5"]["output_tokens"] == 3

    def test_표가_없으면_사용량_행을_안_남긴다(self, 큐) -> None:
        from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        감사 = 가짜감사()
        c = 체커(
            큐=큐,
            run_check=lambda job, outcome: 응답(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            스레드활동=가짜스레드활동(다시_말함=True), 감사=감사,
            run_supersede_check=lambda job, transcript, draft: 응답(ok=True, body=WATCH_SUPERSEDED_TAG),
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        assert not [k for k, _ in 감사.기록 if k == ENGINE_SPEND_KIND]


class Test추가보고대상:
    """When a condition names another channel thread as a report target, the runner posts there, not the check turn."""

    조건 = (
        "재판정 결과를 C01EWFYL077 스레드와 test-weather-simul(C0CFYL69JDS) "
        "착수 글 스레드 1794105022.126019 에 보고"
    )

    def _실행(self, 큐, trust) -> 가짜발행:
        from slack_cli_agent.auth.principal import TrustLevel  # noqa: F401
        큐.enqueue("C01EWFYL077", "1794052435.911239", self.조건, trust=trust)
        발행 = 가짜발행()
        c = 체커(
            큐=큐, run_check=lambda job, outcome: 응답(ok=True, body=f"끝났습니다 {WATCH_DONE_TAG}"),
            발행=발행,
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        return 발행

    def test_소유자_감시는_다른_스레드에도_같은_보고를_올린다(self, 큐) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        발행 = self._실행(큐, TrustLevel.OWNER)
        assert [(c, t) for c, t, _, _ in 발행.게시내역] == [
            ("C01EWFYL077", "1794052435.911239"),
            ("C0CFYL69JDS", "1794105022.126019"),
        ]
        assert 발행.게시내역[0][2] == 발행.게시내역[1][2] == "끝났습니다"

    def test_소유자가_아니면_자기_스레드에만_올린다(self, 큐) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        발행 = self._실행(큐, TrustLevel.GENERAL)
        assert [(c, t) for c, t, _, _ in 발행.게시내역] == [("C01EWFYL077", "1794052435.911239")]

    def test_스레드_ts_없는_채널_언급은_대상이_아니다(self) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchrunner import extra_report_targets
        job = WatchJob(
            id=1, channel="C1", thread_ts="1.1", created_at=0.0, last_run=None,
            condition="C0CFYL69JDS 채널 착수 글 확인 후 보고", trust=TrustLevel.OWNER,
        )
        assert extra_report_targets(job) == []

    def test_확인만_하는_스레드는_보고_대상이_아니다(self) -> None:
        """A thread named only as something to check once received a report."""
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchrunner import extra_report_targets
        job = WatchJob(
            id=1, channel="C01EWFYL077", thread_ts="1794287360.612909", created_at=0.0, last_run=None,
            condition=(
                "erp.vroong.com(1.224.189.147)과 uc.vroong.com(1.224.189.146)에 curl https 접속이 "
                "다시 응답하는지, 그리고 부릉groupware-support 채널 C0AP4R78JMU 의 스레드 ts "
                "1794287282.909599 에 고성진님 원인 답글이 달렸는지 확인"
            ),
            trust=TrustLevel.OWNER,
        )
        assert extra_report_targets(job) == []

    def test_확인턴_안내문에_실행기가_올린다고_적는다(self) -> None:
        from slack_cli_agent.reliability.watchrunner import extra_targets_note
        안내 = extra_targets_note([("C0CFYL69JDS", "1794105022.126019")])
        assert "C0CFYL69JDS" in 안내 and "권한 밖" in 안내
        assert extra_targets_note([]) == ""


class Test감시보고통계푸터:
    """Watch reports in a stats_footer channel carry the same elapsed and model footer as the main reply."""

    @dataclass
    class 푸터채널(가짜채널설정):
        stats_footer: bool = False
        model_footer: bool = True

    @dataclass
    class 푸터발행(가짜발행):
        def apply_stats_footer(self, body, model, rich, *, elapsed, effort, usage):
            return f"{body}\n\n> 걸린 시간 : {elapsed:.0f}초\n> 실행 모델 : {model}"

    def _돌린다(self, 큐, stats_footer: bool, model_footer: bool = True) -> str:
        큐.enqueue("C1", "111.1", "배포 확인")
        발행 = self.푸터발행()
        r = replace(응답(ok=True, body=f"끝{WATCH_DONE_TAG}"), elapsed=42.0, model_asked="m-1")
        c = 체커(
            큐=큐, run_check=lambda job, outcome: r, 발행=발행,
            채널목록=가짜채널목록(
                {"C1": self.푸터채널(rich=True, stats_footer=stats_footer, model_footer=model_footer)}
            ),
        )
        큐.시각["값"] = 2000.0
        c.check_once()
        return 발행.게시내역[0][2]

    def test_stats_footer_채널이면_감시보고에_걸린시간이_붙는다(self, 큐) -> None:
        본문 = self._돌린다(큐, True)
        assert "걸린 시간 : 42초" in 본문
        assert "실행 모델 : m-1" in 본문

    def test_stats_footer_꺼진_채널은_그대로다(self, 큐) -> None:
        assert "걸린 시간" not in self._돌린다(큐, False)

    def test_model_footer_꺼진_채널은_stats_footer여도_붙이지_않는다(self, 큐) -> None:
        본문 = self._돌린다(큐, True, model_footer=False)
        assert "실행 모델" not in 본문


class Test종결보고:
    def test_종결로_시작한_완료보고는_같은_스레드의_다른_감시도_닫는다(self, 큐) -> None:
        큐.enqueue("C1", "1.1", "작업 A", msg_ts="1.2")
        큐.enqueue("C1", "1.1", "작업 B", msg_ts="1.3")
        큐.시각["값"] += 10_000
        리액션 = 가짜리액션()
        c = 체커(
            큐=큐, 리액션=리액션,
            run_check=lambda job, outcome: 응답(
                ok=True, body=f"종결.\n끝 {WATCH_DONE_TAG}"),
        )
        c.check_once()
        assert 큐.open_count() == 0
        assert ("C1", "1.3") in 리액션.완료내역

    def test_미종결_보고는_다른_감시를_닫지_않는다(self, 큐) -> None:
        큐.enqueue("C1", "1.1", "작업 A", msg_ts="1.2")
        큐.enqueue("C1", "1.1", "작업 B", msg_ts="1.3")
        큐.시각["값"] += 10_000
        def run_check(job, outcome):
            if job.condition == "작업 A":
                return 응답(
                    ok=True, body=f"진행 중입니다. 배포는 18:00 쯤 끝날 예정입니다.\n일부 남음 {WATCH_DONE_TAG}"
                )
            return 응답(ok=True, body=WATCH_STILL_TAG)

        체커(큐=큐, run_check=run_check).check_once()
        assert 큐.open_count() == 1

    def test_확인턴_프롬프트는_종결_형식과_반영_구분을_요구한다(self) -> None:
        from slack_cli_agent.reliability.watchrunner import watch_check_prompt

        p = watch_check_prompt("배치", WatchOutcome.UNKNOWN)
        assert "진행 중입니다" in p and "끝날 예정" in p and "반영되지 않은 것" in p
        # A decided outcome ends the watch with this report: no next-check promise.
        for outcome in (WatchOutcome.FAILED, WatchOutcome.SUCCEEDED):
            p = watch_check_prompt("배치", outcome)
            assert "종결" in p and "실패 : <남은 일>" in p and "반영되지 않은 것" in p
            assert "끝날 예정" not in p
