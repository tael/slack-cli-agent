"""CommonMark does not close a bold span when ** sits after punctuation and before a letter."""

from __future__ import annotations

import pytest

from slack_cli_agent.render.bold import fix_bold_flanking


@pytest.mark.parametrize(
    ("src", "want"),
    [
        ("일반 품질 룰은 **8%**였고", "일반 품질 룰은 **8**%였고"),
        ("지적 90개 중 **94%**는 룰에 없던", "지적 90개 중 **94**%는 룰에 없던"),
        ("값**(괄호)**임", "값(**괄호**)임"),
        ("**1.2TB → 85GB.**로", "**1.2TB → 85GB**.로"),
    ],
)
def test_moves_punctuation_outside_where_bold_breaks(src: str, want: str) -> None:
    assert fix_bold_flanking(src) == want


@pytest.mark.parametrize(
    "src",
    [
        "**8%** 수준",
        "**매시 20분 증분 MERGE** 로",
        "**재시도 정책**: maxAttempts 1",
        "**옵션 2로 진행할까요?**",
        "스캔량은 **133GB → 9.9GB** 로 줄어",
        "```\n**8%**였고\n```",
    ],
)
def test_rendered_bold_and_code_blocks_are_left_as_is(src: str) -> None:
    assert fix_bold_flanking(src) == src


def test_if_only_punctuation_is_bold_the_bold_is_removed() -> None:
    assert fix_bold_flanking("값**%**였고") == "값%였고"
