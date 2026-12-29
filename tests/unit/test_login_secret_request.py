from slack_cli_agent.prompt.flow_sections import WORK_ORDER_NOTE


def test_flow_note_asks_for_a_login_secret_with_the_secure_input_button() -> None:
    rule = next(line for line in WORK_ORDER_NOTE.splitlines() if "secure-input" in line)

    assert "비밀번호" in rule
    assert "`secure_input` 이 켜져 있으면" in rule
    assert "로그인해 달라고 하지 않" in rule
    assert "긴 명령보다 먼저" in rule
