"""PreToolUse long_run_guard: a foreground command that allows itself more than the request's time cap is denied."""

from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV
from slack_cli_agent.guard.pretool import long_run_guard

DELEGATING = {AGENT_DELEGATION_ENV: "1"}
SIM_LOOP = (
    "ssh root@host 'export PATH=/root/bin:$PATH; cd /srv/work; for u in U1 U2; do echo \"== $u\"; date; "
    "timeout 280 /root/venv/bin/slack-cli-agent sim --user $u --timeout 260 \"읽기 시험\" 2>&1 | tail -45; done; date'"
)


def _check(
    command: str, env: dict[str, str] | None = None, **data: Any,
) -> hookkit.GuardResult | None:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, **data}
    return long_run_guard.check(hookkit.Call(payload, DELEGATING if env is None else env))


@pytest.mark.parametrize("command", [
    SIM_LOOP,
    "cat > run.py <<'E'\nprint(1)\nE\nPYTHONPATH=. timeout 600 python3 run.py | tail -5",
    "T=$(date +%s); HOME=/root timeout -k 5 10m ./sim",
    "for n in $(seq 1 3); do timeout 200 ./sim $n; done",
    "for n in {1..3}; do\n  timeout 200 ./sim $n\ndone",
])
def test_a_command_that_allows_itself_more_than_the_cap_is_denied(command: str) -> None:
    result = _check(command)

    assert result is not None and result.deny is not None
    assert "백그라운드 명령 블록" in result.deny


@pytest.mark.parametrize("command", [
    "timeout 280 ./sim",
    # Many short steps with a loose timeout each finish well within the cap.
    "for c in lint type comments policy; do timeout 140 tools/checks.sh $c; done",
    # Started together, the runs take as long as the longest one.
    "for u in U1 U2; do timeout 280 ./sim $u & done; wait",
    "run(){ timeout 230 ./sim $1; }; run a & run b & wait",
    "nohup sh -c 'timeout 900 ./sim' > out 2>&1 &",
    "cat > run.sh <<'E'\ntimeout 900 ./sim\nE",
    "git commit -m 'timeout 900 을 뺀다'",
    "./sim --timeout 900",
    # The number of files is not known before the shell expands the pattern.
    "for f in *.json; do timeout 200 ./sim $f; done",
])
def test_a_command_that_fits_or_does_not_hold_the_turn_passes(command: str) -> None:
    assert _check(command) is None


def test_only_the_main_of_a_capped_turn_is_judged() -> None:
    assert _check(SIM_LOOP, env={}) is None
    assert _check(SIM_LOOP, agent_id="a1") is None
    assert _check(SIM_LOOP, env={**DELEGATING, "SCA_VERIFY_NESTED": "1"}) is None
