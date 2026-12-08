"""Decode a learning proposal JSON from the free-form body an engine produces.

Each engine's parse() absorbs the CLI output format, but the model's body arrives as is in `response.body`. Whether it
is wrapped in a code fence or has prose around it differs per engine, so this layer absorbs that.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.core.result import OutcomeKind
from slack_cli_agent.learning.decoder import ProposalDecoder

decoder = ProposalDecoder()
normal = '{"writing_style": ["짧게"], "channel_facts": [], "corrections": [], "note": "없음"}'


class TestExtractFromBody:
    @pytest.mark.parametrize(
        ("shape", "body"),
        [
            ("맨몸", normal),
            ("코드펜스", f"```json\n{normal}\n```"),
            ("언어표시_없는_펜스", f"```\n{normal}\n```"),
            ("앞에_설명", f"분석 결과입니다.\n\n{normal}"),
            ("뒤에_설명", f"{normal}\n\n이상입니다."),
            ("앞뒤_설명", f"결과:\n{normal}\n확인 바랍니다."),
            ("앞뒤_공백", f"\n\n  {normal}  \n\n"),
        ],
    )
    def test_same_proposal_is_extracted_whichever_shape_arrives(self, shape, body) -> None:
        result = decoder.decode(body)
        assert result.is_found, shape
        assert result.value().writing_style == ("짧게",)

    def test_extracts_even_with_braces_inside_description(self) -> None:
        result = decoder.decode(f'형식은 {{"writing_style": [...]}} 입니다.\n\n{normal}')
        assert result.is_found
        assert result.value().writing_style == ("짧게",)

    def test_extracts_even_if_another_brace_follows(self) -> None:
        result = decoder.decode(f"{normal}\n\n총 {{1}} 건입니다.")
        assert result.is_found


class TestWhenAmbiguousOrUnreadable:
    def test_fails_instead_of_choosing_when_two_valid_proposals(self) -> None:
        other = '{"writing_style": ["길게"], "channel_facts": [], "corrections": [], "note": ""}'
        result = decoder.decode(f"{normal}\n\n{other}")
        assert result.kind is OutcomeKind.UNKNOWN

    @pytest.mark.parametrize("body", ["", "   ", "그냥 문장일 뿐이다", "{망가진 json", "[1, 2, 3]"])
    def test_without_a_proposal_the_verdict_is_undecidable(self, body) -> None:
        assert decoder.decode(body).kind is OutcomeKind.UNKNOWN


class TestFieldTypeValidation:
    """tuple() on a non-list silently converts: a string splits per character and a dict keeps only its keys."""

    @pytest.mark.parametrize("value", ['"문장 하나"', '{"a": 1}', "123"])
    def test_a_non_array_value_makes_a_verdict_impossible(self, value) -> None:
        body = f'{{"writing_style": {value}, "channel_facts": [], "corrections": [], "note": ""}}'
        assert decoder.decode(body).kind is OutcomeKind.UNKNOWN

    def test_if_an_array_element_is_not_a_string_a_verdict_is_impossible(self) -> None:
        body = '{"writing_style": [1, 2], "channel_facts": [], "corrections": [], "note": ""}'
        assert decoder.decode(body).kind is OutcomeKind.UNKNOWN

    def test_non_string_note_is_undeterminable(self) -> None:
        body = '{"writing_style": [], "channel_facts": [], "corrections": [], "note": {"a": 1}}'
        assert decoder.decode(body).kind is OutcomeKind.UNKNOWN

    def test_null_is_tolerated_as_a_blank_value(self) -> None:
        body = '{"writing_style": null, "channel_facts": [], "corrections": [], "note": ""}'
        result = decoder.decode(body)
        assert result.is_found
        assert result.value().writing_style == ()

    def test_missing_field_is_left_as_blank_value(self) -> None:
        result = decoder.decode('{"note": "제안 없음"}')
        assert result.is_found
        assert result.value().writing_style == ()
        assert result.value().note == "제안 없음"


class TestUnrelatedObjectIsNotCandidate:
    @pytest.mark.parametrize("body", ["{}", '{"example": true}', '{"a": 1, "b": 2}'])
    def test_no_known_field_means_verdict_impossible(self, body) -> None:
        assert decoder.decode(body).kind is OutcomeKind.UNKNOWN

    def test_a_suggestion_after_an_unrelated_object_is_read(self) -> None:
        result = decoder.decode(f'참고 {{"example": true}} 형식입니다.\n\n{normal}')
        assert result.is_found
        assert result.value().writing_style == ("짧게",)

    def test_note_alone_counts_as_a_proposal(self) -> None:
        result = decoder.decode('{"note": "배울 게 없었다"}')
        assert result.is_found
        assert result.value().note == "배울 게 없었다"


class TestLongBody:
    def test_gives_up_if_there_are_many_unclosed_braces(self) -> None:
        """Passing the remaining string again at every failed brace is O(N^2) in the worst case. Judged by the recorded
        reason for giving up the search, not by timing.
        """
        result = decoder.decode("{" * 100_000 + normal)
        assert result.kind is OutcomeKind.UNKNOWN
        assert "500개" in result.reason

    def test_a_normal_body_that_is_merely_long_is_read_as_is(self) -> None:
        result = decoder.decode("가" * 300_000 + "\n\n" + normal)
        assert result.is_found
