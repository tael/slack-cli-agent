
from __future__ import annotations

from slack_cli_agent.guard.finish_review import ToolCall, Turn, default_registry, fix_unverified

REQ = (
    "[15:36:56 오너]\n- ssh 접속: example.local 과 192.0.2.183 에 agentuser 계정으로 접속했지만 "
    "Permission denied\n접속불가문제 해결."
)


def _edit(path: str) -> ToolCall:
    return ToolCall(name="Edit", input={"file_path": path})


def _bash(cmd: str) -> ToolCall:
    return ToolCall(name="Bash", input={"command": cmd}, result="ok")


def test_it_blocks_fixing_only_guideline_and_calling_it_recurrence_prevention() -> None:
    turn = Turn(answer="접속 문제 해결함.\n- 지식에 규칙 추가", user_prompt=REQ,
                tool_calls=(_bash("ssh -F cfg peteam true"), _edit("/x/persona/knowledge/private-example.md")))
    assert (fix_unverified(turn) or "").startswith("doc_only")


def test_blocks_when_no_retest_after_fix() -> None:
    turn = Turn(answer="재발방지 완료함.", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),))
    assert (fix_unverified(turn) or "").startswith("no_recheck")


def test_blocks_if_failed_target_is_not_reproduced() -> None:
    turn = Turn(answer="해결함. 별칭으로 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"), _bash("ssh -F /x/ssh/config peteam true")))
    hit = fix_unverified(turn) or ""
    assert hit.startswith("target_miss") and "192.0.2.183" in hit and "example.local" in hit


def test_passes_if_reproduced_in_original_shape() -> None:
    turn = Turn(answer="해결함. 두 주소 모두 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh agentuser@example.local true; ssh agentuser@192.0.2.183 true")))
    assert fix_unverified(turn) is None


def test_nothing_fixed_means_not_a_target() -> None:
    turn = Turn(answer="이미 해결됨.", user_prompt=REQ, tool_calls=(_bash("ssh peteam true"),))
    assert fix_unverified(turn) is None


def test_negative_sentence_is_not_a_claim() -> None:
    turn = Turn(answer="15:39 조치로는 재발이 막혀 있지 않았음.", user_prompt=REQ,
                tool_calls=(_edit("/x/persona/knowledge/a.md"),))
    assert fix_unverified(turn) is None


def test_commit_and_apply_reservation_do_not_count_as_modification() -> None:
    turn = Turn(answer="재발방지 완료함.", user_prompt="고쳐",
                tool_calls=(_edit("/x/src/a.py"), _bash("uv run pytest -q"),
                            _bash("git commit -m x && git push"), _bash("printf x > ~/.guchipachi-sca/apply-request")))
    assert fix_unverified(turn) is None


def test_is_registered_in_common_rules() -> None:
    assert "fix_unverified" in default_registry.names()


def test_blocks_if_reproduced_only_with_bypass_option_attached() -> None:
    turn = Turn(answer="해결함. 두 주소 모두 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh -F /x/ssh/config agentuser@example.local true && "
                                  "ssh -i /x/k agentuser@192.0.2.183 true")))
    hit = fix_unverified(turn) or ""
    assert hit.startswith("target_bypass") and "192.0.2.183" in hit


def test_passes_if_bypass_and_original_shape_were_run_together() -> None:
    turn = Turn(answer="해결함. 두 주소 모두 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh -F /x/c agentuser@example.local true; ssh agentuser@example.local true; "
                                  "ssh agentuser@192.0.2.183 true")))
    assert fix_unverified(turn) is None


def test_grep_i_is_not_a_bypass() -> None:
    turn = Turn(answer="해결함.", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh agentuser@example.local true; grep -i 192.0.2.183 /x/known_hosts")))
    assert fix_unverified(turn) is None


def test_another_system_refusing_a_request_is_not_a_fix_claim() -> None:
    for line in ("설정을 바꾼 뒤 저장해, 서버가 충돌로 막음", '요청을 다시 보내자 사이트가 "한도 초과"라며 차단함'):
        turn = Turn(answer=f"점검 결과 FAIL.\n- {line}", tool_calls=(_edit("/x/check.py"),))
        assert fix_unverified(turn) is None, line


def test_blocking_something_named_is_still_a_fix_claim() -> None:
    for line in ("같은 오류가 다시 나는 것을 막았음", "새 훅으로 막음", "서버가 충돌로 막음. 이 문제는 해결함"):
        turn = Turn(answer=line, tool_calls=(_edit("/x/check.py"),))
        assert (fix_unverified(turn) or "").startswith("no_recheck"), line


def test_failed_recheck_does_not_verify_the_fix() -> None:
    failed = ToolCall(name="Bash", input={"command": "uv run pytest -q"}, result="Exit code 1", failed=True)
    turn = Turn(answer="파서 오류를 해결함.", user_prompt="고쳐", tool_calls=(_edit("/x/src/a.py"), failed))
    assert (fix_unverified(turn) or "").startswith("recheck_failed")


def test_successful_recheck_after_failed_one_passes() -> None:
    failed = ToolCall(name="Bash", input={"command": "uv run pytest -q"}, result="Exit code 1", failed=True)
    turn = Turn(answer="파서 오류를 해결함.", user_prompt="고쳐",
                tool_calls=(_edit("/x/src/a.py"), failed, _bash("uv run pytest -q")))
    assert fix_unverified(turn) is None
