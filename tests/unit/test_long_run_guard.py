"""PreToolUse long_run_guard: a foreground command that allows itself more than the request's time cap is denied."""

from __future__ import annotations

from pathlib import Path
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


UI_TEST = "xcodebuild test -project ui.xcodeproj -scheme ui -destination id=0000"
#: A script that runs the UI tests on two simulators, one after the other.
UI_SCRIPT = (
    "#!/bin/bash\ncd \"$(dirname \"$0\")\" || exit 1\nfor t in a b; do\n"
    "  xcodebuild test -project ui.xcodeproj \\\n    -scheme ui > \"$t.log\" 2>&1 || status=1\ndone\n"
)


@pytest.mark.parametrize("command", [
    f"cd ~/ui && xcodegen -q && {UI_TEST} > test.log 2>&1; echo $?; tail -5 test.log",
    "timeout 280 xcodebuild -scheme ui test-without-building | tail -5",
    "xcodebuild -scheme ui -quiet test",
    "xcodebuild -scheme ui -allowProvisioningUpdates test",
    "for u in A B; do LANG=C xcodebuild -scheme ui -destination id=$u test; done",
])
def test_a_foreground_ui_test_is_denied(command: str) -> None:
    result = _check(command)

    assert result is not None and result.deny is not None
    assert result.rule_id == "device_test"
    assert "백그라운드 명령 블록" in result.deny


@pytest.mark.parametrize("command", [
    "cd {dir} && sed -i '' 's/a/b/' project.yml && bash header.sh; date",
    "bash {dir}/header.sh > {dir}/out.txt 2>&1; cat {dir}/out.txt",
    "cd {dir}; ./header.sh",
])
def test_a_ui_test_inside_a_script_the_command_runs_is_denied(tmp_path: Path, command: str) -> None:
    (tmp_path / "header.sh").write_text(UI_SCRIPT, encoding="utf-8")

    result = _check(command.format(dir=tmp_path), cwd="/tmp")

    assert result is not None and result.rule_id == "device_test"


@pytest.mark.parametrize("command", [
    "xcodebuild -project ui.xcodeproj -scheme ui build",
    "xcodebuild -scheme test build",
    "xcodebuild -target test -configuration test -quiet build",
    "pkill -f 'xcodebuild test -project ui.xcodeproj'; pgrep -fl 'expo start|xcodebuild test'",
    "git commit -m 'xcodebuild test 를 뺀다'",
    f"nohup sh -c '{UI_TEST}' > out 2>&1 &",
    f"{UI_TEST} > test.log 2>&1 & echo started",
    "nohup bash {dir}/header.sh > out 2>&1 &",
    "cat {dir}/header.sh; bash -n {dir}/header.sh; chmod +x {dir}/header.sh",
    "bash {dir}/missing.sh",
    f"cat > {{dir}}/new.sh <<'E'\n{UI_TEST}\nE",
])
def test_a_ui_test_that_does_not_hold_the_turn_passes(tmp_path: Path, command: str) -> None:
    (tmp_path / "header.sh").write_text(UI_SCRIPT, encoding="utf-8")

    assert _check(command.replace("{dir}", str(tmp_path)), cwd="/tmp") is None


def test_a_worker_may_run_a_ui_test() -> None:
    assert _check(UI_TEST, agent_id="a1") is None


#: One entry point for the checks of every part of a repository.
CHECK_SCRIPT = (
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    "check_server() (\n  cd server\n  cargo clippy --locked\n  cargo test --locked\n)\n"
    "check_mobile() (\n  cd mobile\n  npm ci && npm test\n)\n"
    "check_evals() (\n  uv run python -m unittest discover -s evals\n)\n"
    'case "$1" in check) shift; for job in ${1:-server mobile evals}; do "check_$job"; done ;; esac\n'
)


def _repo(tmp_path: Path, text: str = CHECK_SCRIPT) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "tool").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("command", [
    "cd {dir} && sed -n 1,60p scripts/tool | head; scripts/tool check 2>&1 | tail -25; echo EXIT=$?",
    "cd {dir} && ./scripts/tool test > out.txt 2>&1; tail out.txt",
    "CARGO_BUILD_JOBS=4 bash {dir}/scripts/tool check",
])
def test_a_foreground_check_of_every_part_of_a_repository_is_denied(tmp_path: Path, command: str) -> None:
    result = _check(command.replace("{dir}", str(_repo(tmp_path))), cwd="/tmp")

    assert result is not None and result.deny is not None
    assert result.rule_id == "full_check"
    assert "백그라운드 명령 블록" in result.deny


@pytest.mark.parametrize("command", [
    "cd {dir} && scripts/tool check server 2>&1 | tail -25",
    "cd {dir} && scripts/tool deploy",
    "cd {dir} && cat scripts/tool check",
    "cd {dir} && nohup scripts/tool check > out.txt 2>&1 &",
    "cd {dir} && scripts/missing check",
    "git commit -m 'scripts/tool check 통과'",
])
def test_one_part_or_a_detached_check_passes(tmp_path: Path, command: str) -> None:
    assert _check(command.replace("{dir}", str(_repo(tmp_path))), cwd="/tmp") is None


def test_a_check_script_of_one_toolchain_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "#!/bin/sh\n# npm test and cargo test run in CI\nuv run ruff check .\nuv run pytest\n")

    assert _check("scripts/tool check", cwd=str(repo)) is None


def test_a_worker_may_run_the_full_check(tmp_path: Path) -> None:
    assert _check("scripts/tool check", cwd=str(_repo(tmp_path)), agent_id="a1") is None
