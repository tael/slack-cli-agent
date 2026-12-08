
from __future__ import annotations

from slack_cli_agent.guard.finish_review import ToolCall, Turn, default_registry, fix_unverified

REQ = (
    "[15:36:56 오너]\n- ssh 접속: MB-peteam.local 과 10.5.201.183 에 peagent 계정으로 접속했지만 "
    "Permission denied\n접속불가문제 해결."
)


def _edit(path: str) -> ToolCall:
    return ToolCall(name="Edit", input={"file_path": path})


def _bash(cmd: str) -> ToolCall:
    return ToolCall(name="Bash", input={"command": cmd}, result="ok")


def test_it_blocks_fixing_only_guideline_and_calling_it_recurrence_prevention() -> None:
    turn = Turn(answer="접속 문제 해결함.\n- 지식에 규칙 추가", user_prompt=REQ,
                tool_calls=(_bash("ssh -F cfg peteam true"), _edit("/x/persona/knowledge/private-taeil.md")))
    assert (fix_unverified(turn) or "").startswith("doc_only")


def test_blocks_when_no_retest_after_fix() -> None:
    turn = Turn(answer="재발방지 완료함.", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),))
    assert (fix_unverified(turn) or "").startswith("no_recheck")


def test_blocks_if_failed_target_is_not_reproduced() -> None:
    turn = Turn(answer="해결함. 별칭으로 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"), _bash("ssh -F /x/ssh/config peteam true")))
    hit = fix_unverified(turn) or ""
    assert hit.startswith("target_miss") and "10.5.201.183" in hit and "MB-peteam.local" in hit


def test_passes_if_reproduced_in_original_shape() -> None:
    turn = Turn(answer="해결함. 두 주소 모두 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh peagent@MB-peteam.local true; ssh peagent@10.5.201.183 true")))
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
                            _bash("ssh -F /x/ssh/config peagent@MB-peteam.local true && "
                                  "ssh -i /x/k peagent@10.5.201.183 true")))
    hit = fix_unverified(turn) or ""
    assert hit.startswith("target_bypass") and "10.5.201.183" in hit


def test_passes_if_bypass_and_original_shape_were_run_together() -> None:
    turn = Turn(answer="해결함. 두 주소 모두 접속됨", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh -F /x/c peagent@MB-peteam.local true; ssh peagent@MB-peteam.local true; "
                                  "ssh peagent@10.5.201.183 true")))
    assert fix_unverified(turn) is None


def test_grep_i_is_not_a_bypass() -> None:
    turn = Turn(answer="해결함.", user_prompt=REQ,
                tool_calls=(_edit("/x/ssh/config"),
                            _bash("ssh peagent@MB-peteam.local true; grep -i 10.5.201.183 /x/known_hosts")))
    assert fix_unverified(turn) is None
