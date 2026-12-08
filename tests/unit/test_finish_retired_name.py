from __future__ import annotations

from pathlib import Path

from slack_cli_agent.guard.finish_review import Turn, default_registry, retired_name


def _env(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "retired_names.txt").write_text("# 주석\n데이전트\ndeagent  # 사용자명\n", encoding="utf-8")
    return {"SCA_STATE_DIR": str(tmp_path)}


def test_it_catches_a_discarded_name_nobody_asked_about(tmp_path: Path) -> None:
    turn = Turn(answer="gh 로그인 정리함.\n\n## 데이전트 상태\n- 잡 0개", user_prompt="gh 인증 바꿔")
    assert retired_name(turn, _env(tmp_path)) == "데이전트"


def test_case_ignored(tmp_path: Path) -> None:
    turn = Turn(answer="DEAGENT 계정 삭제 상태", user_prompt="슬랙 앱 정리")
    assert retired_name(turn, _env(tmp_path)) == "deagent"


def test_passes_when_request_asks_for_that_name(tmp_path: Path) -> None:
    turn = Turn(answer="데이전트는 15:16 삭제됨", user_prompt="데이전트 지금 어때?")
    assert retired_name(turn, _env(tmp_path)) is None


def test_without_a_list_it_passes(tmp_path: Path) -> None:
    turn = Turn(answer="데이전트 상태", user_prompt="x")
    assert retired_name(turn, {}) is None
    assert retired_name(turn, {"SCA_STATE_DIR": str(tmp_path)}) is None


def test_is_registered_in_common_rules() -> None:
    assert "retired_name" in default_registry.names()
