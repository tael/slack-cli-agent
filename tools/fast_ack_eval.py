"""Runs the fast ack prompt on fixed requests with the real model and prints the replies and timings.

Costs one haiku call per case and run, so it is run by hand when the prompt changes:

    PYTHONPATH=src python tools/fast_ack_eval.py --runs 3

Point PYTHONPATH at another checkout's src to measure that version on the same cases.
"""

from __future__ import annotations

import argparse
import os
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path

from slack_cli_agent.core.fast_ack import build_prompt, haiku_command, judge_ack, start_haiku
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.guard.claude_call import ONE_SHOT_JUDGE_ENV

TIMEOUT_SEC = 30.0
#: (kind, request, prior messages). None repeats a prompt example, which the model would copy.
CASES: tuple[tuple[str, str, list[tuple[str, str]]], ...] = (
    ("질문형", "예약 캘린더 동기화 → 실시간으로 되는 거 맞나", []),
    ("버그형", "어제 머지한 PR 이후로 알림이 두 번씩 와. 왜 그런지 봐줘", []),
    ("위임형", "주간 보고서에 가동률 항목 빠져 있던데 추가해서 올려줘", []),
    ("단답형", "#1098 타임아웃 또 났네 이거 뭐임", []),
    ("상태확인형", "아까 돌린 백업 작업 지금 어디까지 됐어?", []),
    ("맥락형", "그럼 그거 왜 실패했는지 확인 좀 해줘 봐",
     [("사용자", "정산 배치 결과 알려줘"), ("봇", "정산 배치 2건 중 1건 실패함")]),
    ("발송형", "거래처 담당자한테 견적서 메일로 보내줘", []),
    ("즉답 가능", "1박 13만원씩 7박이면 전부 얼마인지 계산해줘", []),
    ("인사", "오늘도 고생 많으셨습니다. 감사합니다!", []),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=1)
    runs = parser.parse_args().runs
    env = {**os.environ, **ONE_SHOT_JUDGE_ENV}
    took: list[float] = []
    with tempfile.TemporaryDirectory() as workdir:
        for kind, request, history in CASES:
            for _ in range(runs):
                began = time.monotonic()
                process = start_haiku(haiku_command(), env, Path(workdir), TIMEOUT_SEC)
                try:
                    process.send(build_prompt(request, history, datetime.now(KST)))
                    answer = process.result()
                finally:
                    process.close()
                took.append(time.monotonic() - began)
                verdict, sentence, reason = answer.kind, "", ""
                if verdict == "ok":
                    verdict, sentence, reason = judge_ack(answer.text, request)
                print(f"{took[-1]:5.2f}s  {kind}  {sentence or f'({verdict} {reason})'}", flush=True)
    print(f"호출 {len(took)}회, 중앙값 {statistics.median(took):.2f}s, 최대 {max(took):.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
