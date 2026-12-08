"""ResponseGate characterization tests."""

from __future__ import annotations

import pytest

from slack_cli_agent.slack.gate import AWAITING_DECISION, ResponseGate


@pytest.fixture
def gate() -> ResponseGate:
    return ResponseGate()


class TestWorthAnswering:
    """Judged by vocabulary, not length: short imperatives must still be answered."""

    @pytest.mark.parametrize(
        "text,bot_asked,expected",
        [
            # Words made only of backchannel vocabulary are not an answer.
            ("네넵", False, False),
            ("음", False, False),
            # Only emoji or punctuation left: not an answer.
            ("😊", False, False),
            ("ㅋㅋㅋ", False, False),
            # Short Korean imperatives are answerable; length is not a filter.
            ("올려", False, True),
            # A question with a question mark is answerable even if the bot did not ask.
            ("배포해도 될까요?", False, True),
            # Closing pleasantries without a question mark are not an answer.
            ("잘 부탁드립니다", False, False),
            ("잘 부탁드립니다 감사합니다", False, False),
            # A parenthesized aside is not an answer even where the bot asked.
            ("(하품)", True, False),
            # Where the bot asked, even short text or only emoji/jamo is an answer.
            (":+1:", True, True),
            ("이거", True, True),
            ("네", True, True),
        ],
    )
    def test_matches_original_output(
        self, gate: ResponseGate, text: str, bot_asked: bool, expected: bool
    ) -> None:
        assert gate.worth_answering(text, bot_asked) is expected

    def test_empty_text_is_not_worth_answering(self, gate: ResponseGate) -> None:
        assert gate.worth_answering("") is False
        assert gate.worth_answering(None) is False  # type: ignore[arg-type]

    def test_mutter_only_beats_bot_asked(self, gate: ResponseGate) -> None:
        """The parenthesized-aside check runs before the asked-back check."""
        assert gate.worth_answering("(딴생각)", bot_asked=True) is False


class TestAskedBack:
    """The elapsed-time line is stripped before judging."""

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("지금 반영할까요?", True),
            # A trailing elapsed-time line does not change the asked-back judgment.
            ("지금 반영할까요.\n\n> 걸린 시간 : 42초", True),
            ("네 알겠습니다.", False),
            ("확인해볼까요", True),
        ],
    )
    def test_matches_original_output(
        self, gate: ResponseGate, text: str, expected: bool
    ) -> None:
        assert gate.asked_back(text) is expected


class TestAwaitingDecision:
    """Declarative approval requests carry no question mark or ASKED_BACK ending,
    so a following short agreement must not be dropped as a backchannel.
    """

    def test_the_regex_original_text_equals_the_source(self) -> None:
        assert AWAITING_DECISION.pattern == (
            r"(?:말씀\s*(?:주시면|주세요|주시는\s*대로|부탁)"
            r"|알려\s*주(?:시면|세요)"
            r"|지시\s*(?:주시면|주세요|해\s*주세요)"
            r"|결정(?:해)?\s*주(?:시면|세요)"
            r"|(?:진행|반영|적용|실행|추가|삭제|정리)할지"
            r"|(?:확인|검토|판단|결정)\s*부탁)"
            r"[^\n]{0,40}$"
        )

    @pytest.mark.parametrize(
        "text,expected",
        [
            # Seeks approval without a question mark.
            ("진행할지 말씀 주시면 그때 실행하겠습니다.", True),
            ("반영할지 말씀 주세요.", True),
            ("배포 여부는 지시해 주세요.", True),
            ("삭제할지 결정해 주시면 진행하겠습니다.", True),
            # Matched by neither an ending nor a declarative pattern: not an asked-back.
            ("네 알겠습니다.", False),
            # A sentence already matched by an ending (ASKED_BACK) still matches.
            ("지금 반영할까요?", True),
        ],
    )
    def test_asked_back_also_catches_declarative_approval_request(
        self, gate: ResponseGate, text: str, expected: bool
    ) -> None:
        assert gate.asked_back(text) is expected
