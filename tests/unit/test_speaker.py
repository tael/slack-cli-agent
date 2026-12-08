from __future__ import annotations

from slack_cli_agent.slack.speaker import SpeakerNamer


def make_namer(
    *,
    is_self=lambda msg: False,
    name_resolver=lambda user_id: "",
    bot_display_name="",
    owner_user_id="",
    owner_display_name="",
) -> SpeakerNamer:
    return SpeakerNamer(
        name_resolver=name_resolver,
        is_self=is_self,
        bot_display_name=bot_display_name,
        owner_user_id=owner_user_id,
        owner_display_name=owner_display_name,
    )


class TestSpeakerNamer:
    def test_speech_sent_by_this_bot_is_written_with_bot_display_name(self) -> None:
        namer = make_namer(is_self=lambda msg: True, bot_display_name="테스트봇")
        assert namer.speaker_of({"user": "U_BOT"}) == "테스트봇"

    def test_written_as_bot_if_bot_display_name_absent(self) -> None:
        namer = make_namer(is_self=lambda msg: True, bot_display_name="")
        assert namer.speaker_of({"user": "U_BOT"}) == "봇"

    def test_another_bot_gets_an_other_bot_display_mark_after_its_name(self) -> None:
        namer = make_namer(bot_display_name="테스트봇")
        msg = {"bot_id": "B_OTHER", "bot_profile": {"name": "잠만보"}}
        assert namer.speaker_of(msg) == "잠만보 (다른 봇)"

    def test_unknown_name_of_other_bot_is_written_as_bot_with_unknown_name(self) -> None:
        namer = make_namer()
        msg = {"bot_id": "B_OTHER"}
        assert namer.speaker_of(msg) == "이름 모르는 봇"

    def test_without_another_bots_name_username_is_used_instead(self) -> None:
        namer = make_namer()
        msg = {"bot_id": "B_OTHER", "username": "웹훅이름"}
        assert namer.speaker_of(msg) == "웹훅이름 (다른 봇)"

    def test_owner_user_id_is_written_as_owner_display_name(self) -> None:
        namer = make_namer(owner_user_id="UOWNER", owner_display_name="홍길동")
        assert namer.speaker_of({"user": "UOWNER"}) == "홍길동"

    def test_follows_general_verdict_without_owner_display_name(self) -> None:
        namer = make_namer(
            owner_user_id="UOWNER",
            owner_display_name="",
            name_resolver=lambda uid: {"UOWNER": "김철수"}.get(uid, ""),
        )
        assert namer.speaker_of({"user": "UOWNER"}) == "김철수 <@UOWNER>"

    def test_general_user_writes_name_and_mention_together(self) -> None:
        namer = make_namer(name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""))
        assert namer.speaker_of({"user": "U1"}) == "김철수 <@U1>"

    def test_writes_human_with_unknown_name_when_name_not_found(self) -> None:
        namer = make_namer(name_resolver=lambda uid: "")
        assert namer.speaker_of({"user": "U_UNKNOWN"}) == "이름 모르는 사람 <@U_UNKNOWN>"

    def test_writes_only_name_without_mention_if_no_user_id(self) -> None:
        namer = make_namer(name_resolver=lambda uid: "")
        assert namer.speaker_of({}) == "이름 모르는 사람"
