from __future__ import annotations

import pytest

from slack_cli_agent.core.secrets import OUTBOUND_REDACTED, REDACTED, count_outbound_secrets, redact, redact_outbound

OPENAI_KEY = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz1234567890"
JWT = "eyJhbGciOiJIUzI1NiJ9.payload.sig"

LEAKS = [
    ('{"CLAUDE_CODE_OAUTH_TOKEN": "eyJhbGciOiJIUzI1NiJ9.secret"}', "eyJhbGciOiJIUzI1NiJ9.secret"),
    ("{'CLAUDE_CODE_OAUTH_TOKEN': 'secret_token_1234567890'}", "secret_token_1234567890"),
    ("ANTHROPIC_AUTH_TOKEN=my_proxy_bearer_token_1234567890", "my_proxy_bearer_token_1234567890"),
    (f"OPENAI_API_KEY={OPENAI_KEY}", OPENAI_KEY),
    (f"key {OPENAI_KEY} end", OPENAI_KEY),
    (f"Authorization: Bearer {JWT}", JWT),
    ('CLAUDE_CODE_OAUTH_TOKEN="part1\\"part2_leaked"', "part2_leaked"),
    ("CLAUDE_CODE_OAUTH_TOKEN=eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9.payload.sig"),
]


@pytest.mark.parametrize(("text", "secret"), LEAKS)
def test_redact_masks_every_credential_shape(text: str, secret: str) -> None:
    assert secret not in redact(text)


@pytest.mark.parametrize(("text", "secret"), LEAKS)
def test_redact_outbound_masks_every_credential_shape(text: str, secret: str) -> None:
    out = redact_outbound(text)
    assert secret not in out
    assert OUTBOUND_REDACTED in out
    assert count_outbound_secrets(text) >= 1


@pytest.mark.parametrize("text", ["branch task-ant-migration merged", "예시: sk-ant-example1", "see sk-ant-"])
def test_redact_leaves_prose_alone(text: str) -> None:
    assert redact(text) == text
    assert REDACTED not in redact(text)


def test_redact_keeps_names_and_structure() -> None:
    assert redact("ANTHROPIC_AUTH_TOKEN=abcdef123456 next") == f"ANTHROPIC_AUTH_TOKEN={REDACTED} next"
    assert redact(f"Authorization: Bearer {JWT}") == f"Authorization: Bearer {REDACTED}"


def test_placeholder_values_are_not_masked() -> None:
    assert redact("OPENAI_API_KEY=<your key>") == "OPENAI_API_KEY=<your key>"
    assert redact('{"OPENAI_API_KEY": "<your key>"}') == '{"OPENAI_API_KEY": "<your key>"}'
    assert redact("{'OPENAI_API_KEY': '$KEY'}") == "{'OPENAI_API_KEY': '$KEY'}"
    assert redact_outbound("export ANTHROPIC_AUTH_TOKEN=$TOKEN") == "export ANTHROPIC_AUTH_TOKEN=$TOKEN"


def test_quoted_real_value_is_still_masked() -> None:
    assert redact('{"OPENAI_API_KEY": "abcdef123456"}') == f'{{"OPENAI_API_KEY": {REDACTED}}}'


def test_named_key_is_masked_once_and_counted_once() -> None:
    text = f"OPENAI_API_KEY={OPENAI_KEY} done"
    assert redact_outbound(text) == f"OPENAI_API_KEY={OUTBOUND_REDACTED} done"
    assert count_outbound_secrets(text) == 1
