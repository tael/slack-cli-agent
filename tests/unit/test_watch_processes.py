"""The runner hands a read-only check turn the process states it cannot read."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.reliability.watch_processes import process_snapshot_note
from slack_cli_agent.reliability.watchrunner import watch_check_prompt


def test_lists_alive_and_gone_pids_and_pid_file_value(tmp_path: Path) -> None:
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("85704\n")
    seen: list[list[str]] = []

    def ps(pids: list[str]) -> dict[str, str]:
        seen.append(pids)
        return {"85704": "Sun Nov 29 17:49:43 2026 | worker"}

    note = process_snapshot_note(f"{pid_file} 가 14119 에서 바뀌었는지, 17:20 까지, 커밋 5f5f8a59", ps)
    assert seen == [["14119", "85704"]]
    assert f"- {pid_file} 현재 값 : 85704" in note
    assert "- pid 14119 : 없음(종료됨)" in note
    assert "- pid 85704 : 실행 중, 시작 Sun Nov 29 17:49:43 2026 | worker" in note


def test_no_pids_no_section() -> None:
    assert process_snapshot_note("pytest 전체 통과", lambda pids: {}) == ""


def test_restart_watch_without_pid_path_uses_own_pid_files(tmp_path: Path) -> None:
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("47314\n")
    (tmp_path / "worker.boot.json").write_text('{"pid": 47314, "started_at": 1795949719.8}')

    note = process_snapshot_note(
        "19:58 에 재기동 확인. 조건: pid 파일 변경, 새 프로세스 생존, 이전 프로세스 종료",
        lambda pids: {"47314": "Sun Nov 29 19:55:19 2026 | worker"},
        own_pid_files=(pid_file,),
        registered_at=1795949610.4,
    )
    assert f"- {pid_file} 현재 값 : 47314 (boot.json 시작 " in note
    assert "- pid 47314 : 실행 중" in note
    assert "- 감시 등록 시각 : " in note


def test_restart_watch_naming_one_pid_path_still_gets_the_other(tmp_path: Path) -> None:
    ingress = tmp_path / "ingress.pid"
    worker = tmp_path / "worker.pid"
    ingress.write_text("88097\n")
    worker.write_text("88091\n")

    note = process_snapshot_note(
        f"재기동 확인. {ingress} 가 59482 에서, worker.pid 가 59478 에서 바뀌었고 새 pid 가 살아 있으면 성공",
        lambda pids: {p: "Sun Dec 6 17:58:49 2026 | x" for p in pids if p.startswith("88")},
        own_pid_files=(worker, ingress),
    )
    assert f"- {worker} 현재 값 : 88091" in note
    assert "- pid 88091 : 실행 중" in note
    assert note.count(f"- {ingress} 현재 값") == 1


def test_own_pid_files_skipped_when_not_a_restart_watch(tmp_path: Path) -> None:
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("47314\n")
    assert process_snapshot_note("pytest 전체 통과", lambda pids: {}, own_pid_files=(pid_file,)) == ""


def test_prompt_points_at_the_section() -> None:
    assert "'프로세스 조회' 절" in watch_check_prompt("재기동 확인")


def test_pr_and_issue_numbers_are_not_pids() -> None:
    seen: list[list[str]] = []

    def ps(pids: list[str]) -> dict[str, str]:
        seen.append(pids)
        return {}

    process_snapshot_note("PR 1174 머지, PR #1195 반영, 이슈 #1186 종결, 이슈 1187·1189 종결, 이전 pid 9176 종료", ps)
    assert seen == [["9176"]]
