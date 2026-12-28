"""Analyzes channel history to extract learning proposals.

Each channel is analyzed separately rather than concatenated into one prompt:
combined text gets truncated and silently drops the later channels.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..auth.execution_policy import ExecutionPolicy
from ..engine.base import CallOrigin, EngineRequest
from ..engine.runner import EngineInvoker
from ..engine.tool_selection import ToolSelection
from ..observability.model_cost import record_engine_spend
from ..session.manager import AUTH_FAILURE_REASON, USAGE_LIMIT_REASON
from .decoder import ChannelAnalysisResult, ProposalDecoder
from .progress import ChannelFailure, FailureKind

#: Reasons missing here can be fixed by a retry, so they fall to ENGINE_FAILED.
_FAILURE_KINDS: Mapping[str, FailureKind] = {
    USAGE_LIMIT_REASON: FailureKind.USAGE_LIMIT,
    AUTH_FAILURE_REASON: FailureKind.AUTH_FAILURE,
}

# Re-exported: the result type lives in .decoder, but imports read it from here.
__all__ = [
    "BuildResult", "ChannelAnalysis", "ChannelAnalysisResult",
    "ProposalAnalyzer", "ProposalBuilder",
]


@dataclass(frozen=True)
class ChannelAnalysis:
    """One channel's analysis: either a parsed result or a classified failure.

    The batch needs the engine layer's structured usage_limit signal to tell
    "approve the switch and it works" from "this channel just fails"; a reason
    flattened to a string loses it.
    """

    result: ChannelAnalysisResult | None = None
    failure: ChannelFailure | None = None

    @property
    def ok(self) -> bool:
        return self.result is not None

    @classmethod
    def succeeded(cls, result: ChannelAnalysisResult) -> ChannelAnalysis:
        return cls(result=result)

    @classmethod
    def failed(cls, failure: ChannelFailure) -> ChannelAnalysis:
        return cls(failure=failure)


@dataclass(frozen=True)
class BuildResult:
    """What one analysis round produced, per channel."""

    results: Mapping[str, ChannelAnalysisResult]
    failures: tuple[ChannelFailure, ...]

_PROMPT_TEMPLATE = """아래는 슬랙봇 <<봇>>가 오늘 <<채널>> 채널에서 낸 응답과, 그 뒤에 사람이 남긴 말이다.

이 기록에서 <<봇>>가 앞으로 기억해야 할 것을 뽑아라.

뽑을 것
- 확정된 사실. 조회로 확인됐고 다시 물어봐도 같은 답이 나올 내용
- 사람이 지적한 형식 문제와 그 교정 방향
- 사람이 정정한 내용. <<봇>>가 틀렸고 사람이 바로잡은 것
- 사람이 말로 짚지 않았어도 기록에서 스스로 드러나는 동작 문제.
  같은 답을 중복으로 보낸 것, 부르지 말아야 할 사람을 불러 버린 것,
  하지 말아야 할 말을 한 것 같은, 대화 흐름을 보면 알 수 있는 실수

뽑지 말 것
- 추정과 가설
- 한 번 쓰고 끝날 일회성 값
- 이미 지식 파일에 있는 내용
- 사람의 개인 사정과 사적 대화
- 응답이 기록에 없는 내용을 말했다는 이유만으로 지어냈다고 보는 교정.
  응답 기록에는 사진·첨부·링크 본문이 없어서, 봇이 사진에서 읽은 내용도
  기록만 보면 지어낸 말처럼 보인다

출력 형식. 아래 JSON 하나만 내라. 다른 문장을 붙이지 마라.

{
  "writing_style": ["형식 교정 항목. 없으면 빈 배열"],
  "channel_facts": ["이 채널에서 확정된 사실이나 자기 발견 시행착오. 없으면 빈 배열"],
  "corrections": ["<<봇>>가 틀렸던 것과 바른 내용"],
  "note": "제안이 없으면 그 이유를 한 문장으로"
}

각 항목은 한 문장으로 쓴다. 확정 날짜를 함께 적는다.
근거가 약하면 넣지 마라. 적게 뽑는 편이 낫다."""

_ARCHIVE_LIMIT = 60000
_REACTIONS_LIMIT = 15000


class ProposalAnalyzer:
    """Sends one channel's history to the engine and parses the proposal.

    Goes through EngineInvoker rather than EngineRunner so this path gets the
    same fallback routing as a normal request. Calling the runner directly
    skips FallbackEngine.run(), so a usage limit never switches engines.
    """

    def __init__(
        self,
        invoker: EngineInvoker,
        *,
        model: str | None,
        effort: str,
        workdir: Path,
        bot_name: str,
        decoder: ProposalDecoder | None = None,
        execution_policy: ExecutionPolicy | None = None,
        audit: Callable[..., Any] | None = None,
    ) -> None:
        self._invoker = invoker
        self._audit = audit
        self._model = model
        self._effort = effort
        self._workdir = workdir
        self._bot_name = bot_name
        self._decoder = decoder or ProposalDecoder()
        self._execution_policy = execution_policy or ExecutionPolicy()

    # No tools: the day's history is already in the prompt. The ban is stated
    # rather than left out because claude reads a missing list as "nobody named
    # any tools" and runs with every tool open, Bash and Edit included.
    def analyze_channel(
        self,
        day: str,
        channel_name: str,
        archive_text: str,
        reactions: Sequence[Mapping[str, object]],
    ) -> ChannelAnalysis:
        system_prompt = _PROMPT_TEMPLATE.replace("<<채널>>", channel_name).replace(
            "<<봇>>", self._bot_name
        )
        body = self._build_body(day, channel_name, archive_text, reactions)
        request = EngineRequest(
            prompt=body,
            system_prompt=system_prompt,
            session_id=None,
            resume=False,
            model=self._model,
            effort=self._effort,
            workdir=self._workdir,
            request_id=f"learning-{day}-{channel_name}",
            tools=ToolSelection.forbid_all(),
            # Audited rather than strict: stopping the nightly batch on engines
            # that cannot hold the tool ban would end the learning path there.
            requirements=self._execution_policy.requirements_for(
                config=None, tools=ToolSelection.forbid_all(),
            ),
        )
        # Nobody is waiting on the nightly batch, so it must not spend the
        # fallback's recovery probe that an interactive request needs.
        response = self._invoker.invoke(request, CallOrigin.BACKGROUND)
        # The batch spends tokens with no request row of its own.
        if self._audit is not None:
            record_engine_spend(self._audit, response, purpose="learning_analysis")
        if not response.ok:
            kind = _FAILURE_KINDS.get(response.failure_reason or "", FailureKind.ENGINE_FAILED)
            return ChannelAnalysis.failed(ChannelFailure(
                channel=channel_name, kind=kind,
                detail=response.failure_reason or "분석 실행에 실패했다",
            ))

        outcome = self._decoder.decode(response.body)
        if not outcome.is_found:
            return ChannelAnalysis.failed(ChannelFailure(
                channel=channel_name, kind=FailureKind.DECODE_FAILED, detail=outcome.reason,
            ))
        return ChannelAnalysis.succeeded(outcome.value())

    def _build_body(
        self,
        day: str,
        channel_name: str,
        archive_text: str,
        reactions: Sequence[Mapping[str, object]],
    ) -> str:
        body = (
            f"오늘 날짜 : {day}\n채널 : {channel_name}\n\n"
            f"=== {self._bot_name} 응답 기록 ===\n{archive_text[:_ARCHIVE_LIMIT]}\n\n"
        )
        body += "=== 사람이 남긴 반응 ===\n"
        if reactions:
            body += json.dumps(list(reactions), ensure_ascii=False, indent=2)[:_REACTIONS_LIMIT]
        else:
            body += "(없음)"
        return body


class ChannelAnalyzer(Protocol):
    """What ProposalBuilder needs. ProposalAnalyzer satisfies it."""

    def analyze_channel(
        self,
        day: str,
        channel_name: str,
        archive_text: str,
        reactions: Sequence[Mapping[str, object]],
    ) -> ChannelAnalysis: ...


class ProposalBuilder:
    """Runs one analysis round over the channels it is given.

    Returns per-channel results rather than a merged proposal: the batch has to
    know which channels finished, and failures flattened into the proposal's
    note cannot tell a failed day from an uneventful one.
    """

    def __init__(self, analyzer: ChannelAnalyzer) -> None:
        self._analyzer = analyzer

    def build(
        self,
        day: str,
        channel_archives: Mapping[str, str],
        reactions_by_channel: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
    ) -> BuildResult:
        reactions_by_channel = reactions_by_channel or {}
        results: dict[str, ChannelAnalysisResult] = {}
        failures: list[ChannelFailure] = []

        for channel_name, archive_text in channel_archives.items():
            reactions = reactions_by_channel.get(channel_name, ())
            analysis = self._analyzer.analyze_channel(day, channel_name, archive_text, reactions)
            if analysis.result is not None:
                results[channel_name] = analysis.result
            elif analysis.failure is not None:
                failures.append(analysis.failure)

        return BuildResult(results=results, failures=tuple(failures))
