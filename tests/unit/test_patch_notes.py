"""Patch notes for an install update: rule pass, model fallback, and the report."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from slack_cli_agent.reliability import patch_notes
from slack_cli_agent.reliability.gitcheckout import GitRunner
from slack_cli_agent.reliability.patch_notes import build_patch_notes, rule_notes
from slack_cli_agent.reliability.supervisor import ApplySupervisor

OLD = "97ef7c7" + "0" * 33
NEW = "36ecd6e" + "0" * 33

ETA_SUBJECT = "feat(progress): 진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정 (#591)"


def test_rule_notes_strip_prefix_scope_and_issue_number() -> None:
    assert rule_notes([ETA_SUBJECT]) == ["진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정"]


def test_rule_notes_polish_a_known_noun_ending() -> None:
    assert rule_notes(["fix: 알림 중복 수정 (#12)"]) == ["알림 중복 고쳤어요"]


def test_rule_notes_fold_internal_and_english_commits_into_one_line() -> None:
    subjects = [
        "chore: bump deps",
        "test(supervisor): cover restart",
        "refactor: split guard module",
        "fix: handle None in plan_start._call_claude",
        "docs: 문서 정리",
    ]
    assert rule_notes(subjects) == [patch_notes.INTERNAL_LINE]


def test_rule_notes_cap_at_five_lines_with_the_rest_counted() -> None:
    subjects = [f"feat: 기능 {n}번 추가" for n in range(8)]
    lines = rule_notes(subjects)
    assert len(lines) == 5
    assert lines[-1] == "외 4건의 개선이 더 있어요"


def test_rule_notes_count_internal_commits_in_the_overflow() -> None:
    subjects = [f"feat: 기능 {n}번 추가" for n in range(5)] + ["chore: x", "ci: y"]
    lines = rule_notes(subjects)
    assert len(lines) == 5
    assert lines[-1] == "외 3건의 개선이 더 있어요"


def _git(out: str | None) -> GitRunner:
    def run(args: list[str]) -> str | None:
        assert args[:2] == ["log", "--no-merges"]
        assert args[-1] == f"{OLD}..{NEW}"
        return out

    return run


def test_build_returns_nothing_when_git_lists_no_commits() -> None:
    assert build_patch_notes(_git(None), OLD, NEW, use_model=False) == []


def test_build_uses_valid_model_output() -> None:
    def call(prompt: str, timeout: float) -> str:
        assert timeout <= 15
        return "• 진행 카드에 예상 완료 시각(ETA)이 표시돼요\n- 알림이 덜 시끄러워졌어요\n"

    lines = build_patch_notes(_git(ETA_SUBJECT), OLD, NEW, call=call, use_model=True)
    assert lines == ["진행 카드에 예상 완료 시각(ETA)이 표시돼요", "알림이 덜 시끄러워졌어요"]


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired("claude", 15),
        RuntimeError("boom"),
        FileNotFoundError("claude"),
    ],
)
def test_build_falls_back_to_rules_when_the_model_fails(failure: Exception) -> None:
    def call(prompt: str, timeout: float) -> str:
        raise failure

    lines = build_patch_notes(_git(ETA_SUBJECT), OLD, NEW, call=call, use_model=True)
    assert lines == ["진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정"]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "• 한 줄\n• 두 줄\n• 세 줄\n• 네 줄\n• 다섯 줄\n• 여섯 줄",
        "• " + "길" * 61,
        "• supervisor.py 를 고쳤어요",
        "• 커밋 97ef7c7 이 반영돼요",
        "• _call_claude 를 다듬었어요",
        "• English only line",
    ],
)
def test_build_rejects_model_output_that_fails_validation(output: str) -> None:
    lines = build_patch_notes(_git(ETA_SUBJECT), OLD, NEW, call=lambda prompt, timeout: output, use_model=True)
    assert lines == ["진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정"]


def test_environment_switch_turns_the_model_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(patch_notes.MODEL_ENV, "0")

    def call(prompt: str, timeout: float) -> str:
        raise AssertionError("모델을 부르면 안 된다")

    lines = build_patch_notes(_git(ETA_SUBJECT), OLD, NEW, call=call)
    assert lines == ["진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정"]


def test_model_call_kills_the_group_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **kwargs: object) -> object:
        assert kwargs["timeout"] == 15.0
        assert "haiku" in cmd
        raise subprocess.TimeoutExpired(cmd, 15.0)

    monkeypatch.setattr(patch_notes, "run_in_group", fake_run)
    with pytest.raises(subprocess.TimeoutExpired):
        patch_notes.run_model("x", 15.0)


class _Git:
    def __init__(self) -> None:
        self.head = OLD

    def __call__(self, args: list[str]) -> str | None:
        if args == ["rev-parse", "HEAD"]:
            return self.head
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return "main"
        if args[0] == "status":
            return ""
        if args[0] == "log":
            return ETA_SUBJECT
        raise AssertionError(args)


def _restart_report(tmp_path: Path, notes: Callable[[GitRunner, str, str], list[str]] | None) -> str:
    git = _Git()
    sent: list[str] = []
    sup = ApplySupervisor(
        request_path=tmp_path / "apply-request",
        running_path=tmp_path / "apply-running",
        services=[],
        kickstart=lambda label: True,
        alive=lambda pid: False,
        notify=sent.append,
        now=time.time,
        sleep=lambda sec: None,
        grace_sec=0,
        install_dir=tmp_path,
        git=git,
        install_check_sec=0,
    )
    sup.set_patch_notes(notes)
    sup.tick()
    git.head = NEW
    assert sup.tick() == "restarted"
    assert len(sent) == 1
    return sent[0]


def test_report_shows_notes_first_and_hashes_last(tmp_path: Path) -> None:
    text = _restart_report(tmp_path, lambda git, old, new: build_patch_notes(git, old, new, use_model=False))
    lines = text.splitlines()
    assert lines[0].startswith("*✨ 업데이트 완료 (")
    assert lines[1] == "• 진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정"
    assert "- 변경 : 설치본 갱신 97ef7c7 → 36ecd6e" in lines
    assert lines.index("• 진행 카드에 ETA·완료 예정 시각 표시와 초과 시 재산정") < lines.index(
        "- 변경 : 설치본 갱신 97ef7c7 → 36ecd6e"
    )


def test_report_keeps_minimal_info_when_note_generation_raises(tmp_path: Path) -> None:
    def broken(git: object, old: str, new: str) -> list[str]:
        raise RuntimeError("git log 실패")

    text = _restart_report(tmp_path, broken)
    assert "*재기동 완료*" in text
    assert "- 변경 : 설치본 갱신 97ef7c7 -> 36ecd6e" in text


def test_report_without_a_notes_builder_is_unchanged(tmp_path: Path) -> None:
    text = _restart_report(tmp_path, None)
    assert "*재기동 완료*" in text and "✨" not in text
