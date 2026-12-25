"""The issue manager tells the claude run to close on its own checks."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import issue_prompt
import issue_triage


def test_prompt_does_not_wait_for_chance_cases() -> None:
    text = issue_prompt.PROMPT
    assert "우연히 생길 사례를 기다리지 않는다" in text
    assert "직접 재현해 확인한다" in text
    assert "sca-after-deploy" in text


def test_split_prompt_forbids_chance_cases() -> None:
    assert "우연히 생길 운영 사례" in issue_triage._SPLIT_PROMPT


def test_prompt_substitutes_human_only_criteria_and_keeps_owner_reasons() -> None:
    text = issue_prompt.PROMPT
    assert "사람이 확인한 것처럼 적지 않는다" in text
    assert "원래 기준과 무엇이 다른지" in text
    assert "소유자에게 올리도록 정한 사유는 대체하지 않는다" in text
    assert "하위 이슈에 사람이 해야 끝나는 기준을 쓰지 않는다" in text
