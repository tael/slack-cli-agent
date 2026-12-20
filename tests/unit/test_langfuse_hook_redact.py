"""The Langfuse hook asset masks credentials before anything leaves for Langfuse."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.core.secrets import redact_outbound

_ASSET = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "slack_cli_agent"
    / "assets"
    / "engine"
    / "hooks"
    / "langfuse_hook.py.asset"
)
_START = "# ---- Outbound redaction ----"
_END = "def _start_root_otel_span("

# Fake values built by concatenation so no scanner sees a literal credential.
_SAMPLES = [
    "token " + "xoxb-" + "1234567890-abcdefghij",
    "user " + "xoxp-" + "1234567890-abcdefghij",
    "app " + "xapp-" + "1-A0123456789-abcdefghij",
    "key " + "sk-ant-" + "a" * 40,
    "gh " + "ghp_" + "A" * 36,
    "pat " + "github_pat_" + "B" * 40,
    "aws " + "AKIA" + "A" * 16,
    "Authorization: Bearer " + "abcdefghijkl123456",
    'ANTHROPIC_API_KEY="' + "realvalue123" + '"',
    "-----BEGIN RSA " + "PRIVATE KEY-----\nabc\n-----END RSA " + "PRIVATE KEY-----",
    "plain text with nothing secret",
]


def _load() -> dict[str, Any]:
    text = _ASSET.read_text(encoding="utf-8")
    segment = text[text.index(_START) : text.index(_END)]
    scope: dict[str, Any] = {"re": re, "Any": Any}
    exec(compile(segment, str(_ASSET), "exec"), scope)
    return scope


@pytest.fixture(scope="module")
def hook() -> dict[str, Any]:
    return _load()


@pytest.mark.parametrize("sample", _SAMPLES)
def test_asset_copy_matches_redact_outbound(hook: dict[str, Any], sample: str) -> None:
    assert hook["redact_text"](sample) == redact_outbound(sample)


def test_secret_samples_are_masked(hook: dict[str, Any]) -> None:
    for sample in _SAMPLES[:-1]:
        assert hook["redact_text"](sample) != sample


def test_payload_recurses_through_dicts_and_lists(hook: dict[str, Any]) -> None:
    secret = "xoxb-" + "1234567890-abcdefghij"
    payload = {"a": [secret, {"b": ("x " + secret,)}], "n": 3, "none": None}
    out = hook["redact_payload"](payload)
    assert secret not in repr(out)
    assert out["n"] == 3 and out["none"] is None
    assert isinstance(out["a"][1]["b"], tuple)


def test_every_send_point_is_wrapped() -> None:
    text = _ASSET.read_text(encoding="utf-8")
    assert "obs_kwargs = redact_payload(obs_kwargs)" in text
    assert text.count(".update(output=redact_payload(") == 3
    assert not re.search(r"\.update\(output=(?!redact_payload)", text)
