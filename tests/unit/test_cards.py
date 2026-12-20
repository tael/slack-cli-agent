"""Card sections become Slack container blocks; text without cards is untouched."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.render import cards
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter, block_cost
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.blocks import blocks_text
from slack_cli_agent.slack.publisher import MessagePublisher
from slack_cli_agent.slack.transcript import blocks_to_text

GOLDEN = Path(__file__).parent / "golden" / "plain_answer_payloads.json"

CARD = (
    "결론입니다.\n\n"
    ":::card 🧩 패턴 | 다섯 가지\n"
    "- **Routing** 분류 후 분기\n"
    "- `gate` 사용\n\n"
    "| 패턴 | 예 |\n|---|---|\n| A | B |\n"
    "---\n"
    ":::card 하위 카드 | 설명\n"
    "하위 본문\n"
    ":::\n"
    ":::\n\n"
    "다음 선택지입니다."
)


class Client:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ok": True, "ts": "1.0"}


def _publisher(client: Client) -> MessagePublisher:
    settings = RuntimeSettings()
    blocks = BlockBuilder("봇")
    return MessagePublisher(
        client=client, settings=settings, markdown=MarkdownConverter(),
        splitter=ContentSplitter(settings, blocks), verifier=SplitVerifier(settings),
        blocks=blocks, bot_display_name="봇",
    )


def _post(text: str, rich: bool = True) -> list[dict[str, Any]]:
    client = Client()
    _publisher(client).post("C1", "1.0", text, rich)
    return client.calls


def test_plain_answers_post_exactly_as_before() -> None:
    golden = json.loads(GOLDEN.read_text())
    for rich in (True, False):
        for name, text in golden["inputs"].items():
            key = f"{'rich' if rich else 'plain'}:{name}"
            assert _post(text, rich) == golden["expected"][key], key


def test_card_becomes_container_between_markdown_blocks() -> None:
    blocks = _post(CARD)[0]["blocks"]
    assert [b["type"] for b in blocks] == ["markdown", "container", "markdown"]
    box = blocks[1]
    assert box["title"] == {"type": "plain_text", "text": "🧩 패턴"}
    kinds = [c["type"] for c in box["child_blocks"]]
    assert kinds == ["context", "section", "table", "divider", "header", "context", "section"]
    assert box["child_blocks"][0]["elements"][0]["text"] == "다섯 가지"
    assert box["child_blocks"][1]["text"]["text"] == "• *Routing* 분류 후 분기\n• `gate` 사용"
    assert box["child_blocks"][4]["text"]["text"] == "하위 카드"
    assert "container" not in {c["type"] for c in box["child_blocks"]}
    assert "markdown" not in {c["type"] for c in box["child_blocks"]}


def test_notification_preview_skips_the_marker() -> None:
    assert _post(":::card 🧩 제목 | 부제\n본문\n:::")[0]["text"] == "🧩 제목"


def test_plain_channel_flattens_cards() -> None:
    call = _post(":::card 제목 | 부제\n- 항목\n:::", rich=False)[0]
    assert ":::" not in call["text"]
    assert "*제목*" in call["text"] and "부제" in call["text"]


def test_too_many_children_fall_back_to_markdown() -> None:
    body = "\n---\n".join(f"항목 {i}" for i in range(8))
    blocks = _post(f":::card 제목\n{body}\n:::")[0]["blocks"]
    assert [b["type"] for b in blocks] == ["markdown"]
    assert ":::" not in blocks[0]["text"]


def test_card_without_title_or_body_is_not_a_container() -> None:
    for text in (":::card\n본문\n:::", ":::card 제목\n:::"):
        assert {b["type"] for b in _post(text)[0]["blocks"]} == {"markdown"}


def test_unclosed_card_runs_to_the_end_and_stray_close_is_dropped() -> None:
    blocks = _post(":::card 제목\n본문")[0]["blocks"]
    assert blocks[0]["type"] == "container"
    stray = _post("앞\n:::\n뒤")[0]["blocks"]
    assert ":::" not in stray[0]["text"]


def test_card_markers_inside_a_fence_stay_text() -> None:
    assert not cards.has_card("```\n:::card x\n```")
    assert cards.flatten("```\n:::card x\n:::\n```") == "```\n:::card x\n:::\n```"


def test_long_section_is_cut_to_slack_limit() -> None:
    text = ":::card 제목\n" + "\n".join("가" * 100 for _ in range(80)) + "\n:::"
    box = _post(text)[0]["blocks"][0]
    assert len(box["child_blocks"]) == 3
    assert all(len(c["text"]["text"]) <= cards.SECTION_LIMIT for c in box["child_blocks"])


def test_card_counts_as_one_block_and_stays_whole_when_splitting() -> None:
    assert block_cost(CARD) == 3
    settings = RuntimeSettings()
    splitter = ContentSplitter(settings, BlockBuilder("봇"))
    big = CARD.replace("하위 본문", "하위 본문 " * 150)
    pieces = splitter.split_for_blocks("\n<<<SPLIT>>>\n".join([big, big]))
    assert len(pieces) == 2
    assert all(cards.segments(p) and not SplitVerifier(settings).verify_chunks(p, [p]) for p in pieces)


def test_oversize_card_splits_at_blank_lines_with_markers_repeated() -> None:
    body = "\n\n".join("가" * 300 for _ in range(6))
    pieces = cards.split_card(f":::card 제목 | 부제\n{body}\n:::", 700)
    assert len(pieces) > 1
    assert all(p.startswith(":::card 제목 | 부제\n") and p.endswith("\n:::") for p in pieces)


def test_verifier_flags_a_split_that_opens_a_card_without_closing_it() -> None:
    verifier = SplitVerifier(RuntimeSettings())
    source = ":::card 제목\n본문\n:::"
    problems = verifier.verify_chunks(source, [":::card 제목\n본문", ":::"])
    assert any("카드" in p.reason for p in problems)
    assert not verifier.verify_chunks(source, [source])


def test_container_text_is_readable_when_read_back() -> None:
    blocks = _post(":::card 제목 | 부제\n- 항목\n:::")[0]["blocks"]
    assert blocks_text(blocks) == "제목\n부제\n• 항목"
    assert blocks_to_text(blocks) == "**제목**\n\n부제\n\n• 항목"


def test_bullets_inside_a_code_fence_stay_untouched_in_a_card() -> None:
    text = ":::card 코드\n- 밖\n```yaml\nitems:\n  - x\n- y\n```\n- 뒤\n:::"
    box = _post(text)[0]["blocks"][0]
    sections = [c["text"]["text"] for c in box["child_blocks"] if c["type"] == "section"]
    assert sections == ["• 밖\n```yaml\nitems:\n  - x\n- y\n```\n• 뒤"]
