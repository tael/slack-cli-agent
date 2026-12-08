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

transcript = """\
[10:01] <사용자> 어제 배포한 거 지표 어떻게 나왔어?
[10:02] <봇> 어제 배포분은 아직 관측 구간이 짧습니다. 오늘 18시에 다시 보겠습니다.
[10:05] <사용자> 그렇게 길게 쓰지 말고 짧게 답해라
[10:06] <봇> 알겠습니다.
"""


def run_probe(profile_name: str) -> None:
    from slack_cli_agent.cli import resolver_for

    profile = Profile.load(profile_name, [PROFILE_DIR])
    app = Application.from_profile(profile, resolver=resolver_for(profile))
    try:
        analyzer = ProposalAnalyzer(
            app.engine_invoker,
            model=app._settings.learning_model or None,
            effort=app._settings.learning_effort,
            workdir=profile.work_root,
            bot_name=profile.display_name,
        )
        result = analyzer.analyze_channel("2026-09-17", "테스트채널", transcript, [])
    finally:
        app.close()

    engine = profile.primary_engine.type
    if result.ok:
        r = result.result
        print(f"[{profile_name}/{engine}] 제안 나옴 — 문체 {len(r.writing_style)}건, "
              f"채널사실 {len(r.channel_facts)}건, 교정 {len(r.corrections)}건")
        for item in list(r.writing_style) + list(r.corrections):
            print(f"    · {item}")
        if r.note:
            print(f"    note: {r.note[:200]}")
    else:
        f = result.failure
        print(f"[{profile_name}/{engine}] 실패 — kind={f.kind} reason={str(f.reason)[:400]}")


for bot in sys.argv[1:]:
    run_probe(bot)
