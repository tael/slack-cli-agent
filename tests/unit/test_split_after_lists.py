from slack_cli_agent.render.blocks import BlockBuilder

B = BlockBuilder("봇")


def test_bold_question_after_blank_line_is_split_off_separately():
    text = "## 질문\n- 상위\n  - 하위\n\n**진행할까요?** 뒤 문장."
    assert B.split_after_lists(text) == ["## 질문\n- 상위\n  - 하위", "**진행할까요?** 뒤 문장."]


def test_paragraph_joined_without_blank_line_is_split_off_too():
    assert B.split_after_lists("- a\n**질문**") == ["- a", "**질문**"]


def test_an_indented_continuation_is_kept_in_the_item():
    text = "- a\n  이어지는 설명\n- b"
    assert B.split_after_lists(text) == [text]


def test_without_a_list_it_is_as_is():
    text = "첫 줄\n\n둘째 문단"
    assert B.split_after_lists(text) == [text]


def test_heading_quote_and_table_after_a_list_are_not_detached():
    for tail in ("## 다음", "> 걸린 시간 : 1초", "| a | b |"):
        text = f"- a\n\n{tail}"
        assert B.split_after_lists(text) == [text]


def test_inside_code_fence_is_not_cut():
    text = "```\n- a\n본문\n```"
    assert B.split_after_lists(text) == [text]


def test_a_numbered_list_is_the_same():
    assert B.split_after_lists("1. a\n2. b\n\n결론") == ["1. a\n2. b", "결론"]


def test_reproduces_down_to_source_footer():
    text = "- q\n  - r\n\n**진행할까요?** 방식입니다.\n\n> 걸린 시간 : 72초\n> 실행 모델 : x"
    parts = B.split_after_lists(text)
    assert parts == ["- q\n  - r", "**진행할까요?** 방식입니다.\n\n> 걸린 시간 : 72초\n> 실행 모델 : x"]


def test_after_a_list_fragment_it_attaches_a_blank_line_marker():
    """Splitting alone renders the paragraph glued to the bullet above in Slack; chunks after the first get a ZWSP line
    first.
    """
    from slack_cli_agent.slack.publisher import MessagePublisher

    pub = MessagePublisher.__new__(MessagePublisher)
    pub._blocks = B
    payload = pub._rich_payload("- a\n  - b\n\n**진행할까요?** 뒤", split_note=False)
    texts = [b["text"] for b in payload.blocks]
    assert texts == ["- a\n  - b", "​\n**진행할까요?** 뒤"]
    assert payload.body.startswith("- a")


def test_without_a_list_there_is_no_marker_either():
    from slack_cli_agent.slack.publisher import MessagePublisher

    pub = MessagePublisher.__new__(MessagePublisher)
    pub._blocks = B
    payload = pub._rich_payload("첫 줄\n\n둘째", split_note=False)
    assert [b["text"] for b in payload.blocks] == ["첫 줄\n\n둘째"]
