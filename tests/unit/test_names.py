from __future__ import annotations

from typing import Any

from slack_sdk.errors import SlackClientError

from slack_cli_agent.slack.names import DisplayNameResolver, UserNamer


class _FakeSlackClient:

    def __init__(self, profiles: dict[str, dict[str, Any]] | None = None) -> None:
        self._profiles = profiles or {}
        self.call_count = 0

    def users_info(self, user: str) -> dict[str, Any]:
        self.call_count += 1
        if user not in self._profiles:
            raise SlackClientError("사용자 정보 조회 실패")
        return {"user": self._profiles[user]}


def _profile(*, real_name: str = "", display_name: str = "", name: str = "") -> dict[str, Any]:
    return {"profile": {"real_name": real_name, "display_name": display_name}, "name": name}


def test_resolve_empty_user_id_returns_empty_without_calling_client() -> None:
    client = _FakeSlackClient()
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("") == ""
    assert client.call_count == 0


def test_resolve_prefers_real_name_over_display_name_and_name() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동", display_name="길동이", name="alice"),
        }
    )
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("U_ALICE") == "홍길동"


def test_resolve_falls_back_to_display_name_when_real_name_empty() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="", display_name="길동이", name="alice"),
        }
    )
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("U_ALICE") == "길동이"


def test_resolve_falls_back_to_name_when_profile_fields_empty() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="", display_name="", name="alice"),
        }
    )
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("U_ALICE") == "alice"


def test_resolve_caches_lookup_across_calls() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("U_ALICE") == "홍길동"
    assert resolver.resolve("U_ALICE") == "홍길동"
    assert client.call_count == 1


def test_resolve_failure_returns_empty_and_is_not_retried_at_once() -> None:
    client = _FakeSlackClient({})
    resolver = DisplayNameResolver(client)

    assert resolver.resolve("U_UNKNOWN") == ""
    assert resolver.resolve("U_UNKNOWN") == ""
    assert client.call_count == 1


def test_failed_name_lookup_is_asked_again_after_interval() -> None:
    """One users.info failure must not be cached as an empty name, or the speaker shows
    as a bare ID for the process lifetime. No re-ask within the interval.
    """
    client = _FakeSlackClient({})
    clock_time = {"값": 0.0}
    resolver = DisplayNameResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    assert resolver.resolve("U0REI") == ""
    assert resolver.resolve("U0REI") == ""
    assert client.call_count == 1

    client._profiles["U0REI"] = _profile(real_name="구치파치")
    clock_time["값"] = 61.0

    assert resolver.resolve("U0REI") == "구치파치"
    assert resolver.name_table()["구치파치"] == "U0REI"


def test_successful_name_lookup_is_not_asked_again_after_interval() -> None:
    client = _FakeSlackClient({"U0REI": _profile(real_name="구치파치")})
    clock_time = {"값": 0.0}
    resolver = DisplayNameResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    resolver.resolve("U0REI")
    clock_time["값"] = 6000.0
    resolver.resolve("U0REI")

    assert client.call_count == 1


def test_successful_response_with_blank_name_is_cached_not_failure() -> None:
    client = _FakeSlackClient({"U0EMPTY": _profile()})
    clock_time = {"값": 0.0}
    resolver = DisplayNameResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    assert resolver.resolve("U0EMPTY") == ""
    clock_time["값"] = 6000.0
    assert resolver.resolve("U0EMPTY") == ""
    assert client.call_count == 1


def test_successful_resolve_populates_name_table() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)
    resolver.resolve("U_ALICE")

    assert resolver.name_table()["홍길동"] == "U_ALICE"


def test_display_name_with_space_registers_head_token_too() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동 개발팀"),
        }
    )
    resolver = DisplayNameResolver(client)
    resolver.resolve("U_ALICE")

    table = resolver.name_table()
    assert table["홍길동 개발팀"] == "U_ALICE"
    assert table["홍길동"] == "U_ALICE"


def test_name_table_does_not_overwrite_existing_mapping() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
            "U_BOB": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)
    resolver.resolve("U_ALICE")
    resolver.resolve("U_BOB")

    assert resolver.name_table()["홍길동"] == "U_ALICE"


def test_register_adds_external_mapping() -> None:
    client = _FakeSlackClient()
    resolver = DisplayNameResolver(client)

    resolver.register("홍길동", "U_ALICE")

    assert resolver.name_table()["홍길동"] == "U_ALICE"


def test_register_does_not_overwrite_existing_mapping() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)
    resolver.resolve("U_ALICE")

    resolver.register("홍길동", "U_BOB")

    assert resolver.name_table()["홍길동"] == "U_ALICE"


def test_name_table_returns_copy_not_internal_state() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)
    resolver.resolve("U_ALICE")

    table = resolver.name_table()
    table["침입"] = "U_MALLORY"

    assert "침입" not in resolver.name_table()


def test_call_matches_resolve() -> None:
    client = _FakeSlackClient(
        {
            "U_ALICE": _profile(real_name="홍길동"),
        }
    )
    resolver = DisplayNameResolver(client)

    assert resolver("U_ALICE") == resolver.resolve("U_ALICE")
    assert client.call_count == 1




def _bot_profile(*, is_bot: bool = False, user_id: str = "U1") -> dict[str, Any]:
    return {"id": user_id, "is_bot": is_bot, "profile": {}, "name": ""}


def test_bot_account_is_seen_as_bot() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient({"U0REI": _bot_profile(is_bot=True, user_id="U0REI")})

    assert BotUserResolver(client).is_bot("U0REI") is True


def test_human_account_is_not_bot() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient({"U0TAEL": _bot_profile(user_id="U0TAEL")})

    assert BotUserResolver(client).is_bot("U0TAEL") is False


def test_slack_bot_is_also_seen_as_bot() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient({"USLACKBOT": _bot_profile(user_id="USLACKBOT")})

    assert BotUserResolver(client).is_bot("USLACKBOT") is True


def test_when_the_lookup_cannot_be_done_it_is_treated_as_a_human() -> None:
    """This judgment is used to strip mentions. Reading a failed lookup as a bot would
    strip a human mention on a transient outage. The owner-only channel check does the
    opposite and treats a failure as a bot, where reading it as human would raise a
    false alarm."""
    from slack_cli_agent.slack.names import BotUserResolver

    assert BotUserResolver(_FakeSlackClient()).is_bot("U0GONE") is False


def test_asking_same_user_twice_looks_up_once() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient({"U0REI": _bot_profile(is_bot=True, user_id="U0REI")})
    resolver = BotUserResolver(client)

    resolver.is_bot("U0REI")
    resolver.is_bot("U0REI")

    assert client.call_count == 1


def test_a_lookup_failure_is_asked_again_after_an_interval() -> None:
    """Caching a failure as human leaves that bot's mention unstripped for the whole
    process lifetime, so the loop it was meant to stop still happens. Asking again every
    time costs one lookup per mention per answer, hence the interval."""
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient()
    clock_time = {"값": 0.0}
    resolver = BotUserResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    resolver.is_bot("U0GONE")
    resolver.is_bot("U0GONE")
    assert client.call_count == 1

    clock_time["값"] = 61.0
    resolver.is_bot("U0GONE")
    assert client.call_count == 2


def test_becomes_bot_when_revived_after_failure() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient()
    clock_time = {"값": 0.0}
    resolver = BotUserResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    assert resolver.is_bot("U0REI") is False

    client._profiles["U0REI"] = _bot_profile(is_bot=True, user_id="U0REI")
    clock_time["값"] = 61.0

    assert resolver.is_bot("U0REI") is True


def test_successful_verdict_is_not_asked_again() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient({"U0REI": _bot_profile(is_bot=True, user_id="U0REI")})
    clock_time = {"값": 0.0}
    resolver = BotUserResolver(client, clock=lambda: clock_time["값"], retry_interval_sec=60.0)

    resolver.is_bot("U0REI")
    clock_time["값"] = 6000.0
    resolver.is_bot("U0REI")

    assert client.call_count == 1


def test_does_not_look_up_empty_user_id() -> None:
    from slack_cli_agent.slack.names import BotUserResolver

    client = _FakeSlackClient()

    assert BotUserResolver(client).is_bot("") is False
    assert client.call_count == 0


class _fake_identity:
    def __init__(self, user_id: str = "") -> None:
        self.user_id = user_id


class TestUserNamer:
    """The bot itself must get the same name as speaker and as mention; mixing
    display_name and real_name produced two different names.
    """

    def test_bot_itself_is_called_by_profile_display_name(self) -> None:
        namer = UserNamer(
            lambda uid: "Shinji Ikari Bot",
            identity=_fake_identity("UBOT"),
            bot_display_name="신지",
        )
        assert namer.name_of("UBOT") == "신지"

    def test_another_person_uses_the_resolver_result_as_is(self) -> None:
        namer = UserNamer(
            lambda uid: "홍길동", identity=_fake_identity("UBOT"), bot_display_name="신지"
        )
        assert namer.name_of("U1") == "홍길동"

    def test_uses_owner_display_name_when_present(self) -> None:
        namer = UserNamer(
            lambda uid: "Gildong Hong",
            identity=_fake_identity("UBOT"),
            bot_display_name="신지",
            owner_user_id="UOWNER",
            owner_display_name="대표",
        )
        assert namer.name_of("UOWNER") == "대표"

    def test_falls_back_to_resolver_when_display_name_is_blank(self) -> None:
        namer = UserNamer(lambda uid: "Shinji Ikari Bot", identity=_fake_identity("UBOT"))
        assert namer.name_of("UBOT") == "Shinji Ikari Bot"

    def test_falls_back_to_resolver_even_if_identity_lookup_blows_up(self) -> None:
        """Identity comes from a Slack lookup and can fail. If the name is then missing, the
        whole transcript gets blank names."""

        class raising_identity:
            @property
            def user_id(self) -> str:
                raise SlackClientError("auth_test 실패")

        namer = UserNamer(
            lambda uid: "홍길동", identity=raising_identity(), bot_display_name="신지"
        )
        assert namer.name_of("U1") == "홍길동"

    def test_can_be_dropped_into_the_resolver_slot_as_is(self) -> None:
        namer = UserNamer(
            lambda uid: "Shinji Ikari Bot",
            identity=_fake_identity("UBOT"),
            bot_display_name="신지",
        )
        assert namer("UBOT") == "신지"
