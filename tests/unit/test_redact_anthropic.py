from __future__ import annotations

from slack_cli_agent.core.secrets import REDACTED, contains_secret, redact


def test_redact_masks_anthropic_keys_and_oauth_tokens() -> None:
    key = "sk-ant-oat01-" + "Qw3rTy9u" * 5
    out = redact(f"a {key} b")
    assert key not in out and REDACTED in out


def test_redact_masks_the_oauth_env_value_but_keeps_the_name() -> None:
    out = redact("CLAUDE_CODE_OAUTH_TOKEN=abc.def_123 next")
    assert out == f"CLAUDE_CODE_OAUTH_TOKEN={REDACTED} next"


def test_redact_keeps_quoted_oauth_value_masked() -> None:
    out = redact('export CLAUDE_CODE_OAUTH_TOKEN="abc def"')
    assert "abc" not in out


def test_plain_text_and_slack_behaviour_unchanged() -> None:
    assert redact("sk-learn is a library") == "sk-learn is a library"
    assert redact("xoxb-123456") == REDACTED
    assert contains_secret("xoxb-123456")
    assert not contains_secret("sk-ant-oat01-" + "Qw3rTy9u" * 5)


def test_oauth_env_name_needs_an_identifier_boundary() -> None:
    assert redact("NOT_CLAUDE_CODE_OAUTH_TOKEN=public") == "NOT_CLAUDE_CODE_OAUTH_TOKEN=public"
