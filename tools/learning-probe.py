"""Probe whether the learning batch analysis yields proposals regardless of engine.

    ~/.<bot>/venv/bin/python tools/learning-probe.py shinji rei asuka

Each bot has its own venv, so the repo python3 does not run it. The Slack token
is read from the profile credentials file.

Read-only: analyze_channel only calls the engine and decodes the result.

ok=False is not necessarily an engine defect: usage limits and format mismatches
differ, so print failure.kind together with the head of the raw text.
"""
import sys
from pathlib import Path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.application import Application
from slack_cli_agent.learning.analyzer import ProposalAnalyzer

PROFILE_DIR = Path(__file__).resolve().parent.parent / "profiles"

기록 = """\
[10:01] <사용자> 어제 배포한 거 지표 어떻게 나왔어?
[10:02] <봇> 어제 배포분은 아직 관측 구간이 짧습니다. 오늘 18시에 다시 보겠습니다.
[10:05] <사용자> 그렇게 길게 쓰지 말고 짧게 답해라
[10:06] <봇> 알겠습니다.
"""


def 돌린다(이름: str) -> None:
    from slack_cli_agent.cli import resolver_for

    프로필 = Profile.load(이름, [PROFILE_DIR])
    app = Application.from_profile(프로필, resolver=resolver_for(프로필))
    try:
        분석기 = ProposalAnalyzer(
            app.engine_invoker,
            model=app._settings.learning_model or None,
            effort=app._settings.learning_effort,
            workdir=프로필.work_root,
            bot_name=프로필.display_name,
        )
        결과 = 분석기.analyze_channel("2026-09-17", "테스트채널", 기록, [])
    finally:
        app.close()

    엔진 = 프로필.primary_engine.type
    if 결과.ok:
        r = 결과.result
        print(f"[{이름}/{엔진}] 제안 나옴 — 문체 {len(r.writing_style)}건, "
              f"채널사실 {len(r.channel_facts)}건, 교정 {len(r.corrections)}건")
        for 항목 in list(r.writing_style) + list(r.corrections):
            print(f"    · {항목}")
        if r.note:
            print(f"    note: {r.note[:200]}")
    else:
        f = 결과.failure
        print(f"[{이름}/{엔진}] 실패 — kind={f.kind} reason={str(f.reason)[:400]}")


for 봇 in sys.argv[1:]:
    돌린다(봇)
