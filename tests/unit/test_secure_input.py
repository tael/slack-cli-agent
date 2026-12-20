from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

from slack_sdk.errors import SlackClientError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.slack import keychain_backend as kb
from slack_cli_agent.slack import secure_input as si
from slack_cli_agent.slack.gateway import SlackGateway

OWNER = "U_OWNER"
SECRET = "pw-Z9!x7#Q2"


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> dict[str, Any]:
            self.calls.append((name, kwargs))
            return {"ok": True, "ts": "1.1"}

        return call

    def named(self, name: str) -> list[dict[str, Any]]:
        return [kw for n, kw in self.calls if n == name]


def make(now: float = 1000.0):
    client, saved = FakeClient(), []
    service = si.SecureInput(
        client, OWNER, save=lambda t, v: saved.append((t, v)), now=lambda: now
    )
    return service, client, saved


def click(user: str = OWNER, value: str = "otp|1600") -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "trigger_id": "T1",
        "channel": {"id": "D1"},
        "message": {"ts": "5.5", "thread_ts": "4.4"},
        "actions": [{"action_id": si.ACTION_OPEN, "value": value}],
    }


def submit(user: str = OWNER, value: str = SECRET, exp: int = 1600) -> dict[str, Any]:
    meta = {"target": "otp", "exp": exp, "channel": "D1", "ts": "5.5", "thread_ts": "4.4"}
    return {
        "type": "view_submission",
        "user": {"id": user},
        "view": {
            "callback_id": si.CALLBACK_ID,
            "private_metadata": json.dumps(meta),
            "state": {"values": {si.BLOCK_ID: {si.INPUT_ACTION_ID: {"value": value}}}},
        },
    }


def test_owner_click_opens_modal() -> None:
    service, client, _ = make()
    assert service.handle(click()) is None
    opened = client.named("views_open")
    assert len(opened) == 1 and opened[0]["trigger_id"] == "T1"
    meta = json.loads(opened[0]["view"]["private_metadata"])
    assert meta["target"] == "otp" and SECRET not in json.dumps(opened[0])


def test_non_owner_click_does_not_open_modal() -> None:
    service, client, _ = make()
    service.handle(click(user="U_OTHER"))
    assert client.named("views_open") == []


def test_an_expired_click_gives_only_guidance_instead_of_a_modal() -> None:
    service, client, _ = make(now=2000.0)
    service.handle(click())
    assert client.named("views_open") == []
    assert client.named("chat_postEphemeral")


def test_the_submitted_value_goes_only_to_the_repository_and_not_to_the_notification() -> None:
    service, client, saved = make()
    assert service.handle(submit()) is None
    assert saved == [("otp", SECRET)]
    assert SECRET not in json.dumps(client.calls)
    assert client.named("chat_update") and not client.named("chat_postMessage")


def test_non_owner_submission_is_not_stored() -> None:
    service, _, saved = make()
    answer = service.handle(submit(user="U_OTHER"))
    assert saved == [] and answer["response_action"] == "errors"


def test_an_expired_submission_is_not_stored() -> None:
    service, _, saved = make(now=2000.0)
    answer = service.handle(submit())
    assert saved == [] and answer["response_action"] == "errors"


def test_returns_empty_value_and_multiple_lines_as_error() -> None:
    service, _, saved = make()
    assert service.handle(submit(value=""))["response_action"] == "errors"
    assert service.handle(submit(value="a\nb"))["response_action"] == "errors"
    assert saved == []


def test_also_stores_korean_text_values() -> None:
    service, _, saved = make()
    assert service.handle(submit(value="비밀번호-테스트")) is None
    assert saved == [("otp", "비밀번호-테스트")]


def test_after_saving_the_bot_is_woken_by_a_mention_event_in_the_owners_name() -> None:
    import threading

    got: list[dict[str, Any]] = []
    done = threading.Event()

    def on_saved(event: dict[str, Any]) -> None:
        got.append(event)
        done.set()

    client, saved = FakeClient(), []
    service = si.SecureInput(
        client, OWNER, save=lambda t, v: saved.append((t, v)), now=lambda: 1000.0,
        on_saved=on_saved, bot_user_id=lambda: "UBOT",
    )
    service.handle(submit())
    assert done.wait(2)
    event = got[0]
    assert event["type"] == "app_mention" and event["user"] == OWNER
    assert event["channel"] == "D1" and event["thread_ts"] == "4.4" and event["ts"] == "5.5"
    assert "<@UBOT>" in event["text"] and SECRET not in json.dumps(event)
    assert "bot_id" not in event


def test_a_failed_submission_does_not_wake_the_bot() -> None:
    got: list[Any] = []
    client = FakeClient()

    def boom(target: str, value: str) -> None:
        raise SlackClientError("x")

    service = si.SecureInput(client, OWNER, save=boom, now=lambda: 1000.0, on_saved=got.append)
    service.handle(submit())
    assert got == []


def test_a_save_failure_returns_an_error_and_does_not_log_the_value(caplog) -> None:
    client = FakeClient()

    def boom(target: str, value: str) -> None:
        raise RuntimeError("키체인 저장 실패")

    service = si.SecureInput(client, OWNER, save=boom, now=lambda: 1000.0)
    with caplog.at_level(logging.DEBUG):
        answer = service.handle(submit())
    assert answer is not None
    assert answer["response_action"] == "errors"
    assert SECRET not in caplog.text


def test_target_name_validation() -> None:
    assert si.valid_target("agentuser-google.2fa")
    assert not si.valid_target("a b")
    assert not si.valid_target("../x")
    assert not si.valid_target("")


def test_gateway_does_not_handle_interactive_without_handler() -> None:
    gateway = SlackGateway(FakeClient())
    assert not gateway.has_interactive_handler()
    assert gateway.handle_interactive({"type": "block_actions"}) is None


def test_gateway_swallows_handler_exception_and_pins_logger_to_info(caplog) -> None:
    gateway = SlackGateway(FakeClient())

    def bad(payload: Any) -> None:
        raise SlackClientError("x")

    logging.getLogger("slack_sdk").setLevel(logging.DEBUG)
    gateway.set_interactive_handler(bad)
    assert gateway.handle_interactive({"type": "view_submission"}) is None
    assert logging.getLogger("slack_sdk").level == logging.INFO


def test_feature_is_off_by_default() -> None:
    assert RuntimeSettings().secure_input is False
    assert RuntimeSettings().override({"secure_input": True}).secure_input is True


def test_request_phrase_can_be_changed() -> None:
    blocks = si.request_blocks("otp", 1600.0, prompt="인증문자를 확인하고 입력해 주세요")
    assert "인증문자를 확인하고 입력해 주세요" in blocks[0]["text"]["text"]
    assert "otp" in blocks[0]["text"]["text"]


def test_keychain_name_and_notification_use_profile_name() -> None:
    assert si.keychain_service("otp", "guchipachi") == "guchipachi/otp"
    client = FakeClient()
    service = si.SecureInput(
        client, OWNER, save=lambda t, v: None, now=lambda: 1000.0, keychain_prefix="guchipachi"
    )
    service.handle(submit())
    texts = json.dumps(client.calls, ensure_ascii=False)
    assert "guchipachi/otp" in texts and "shinji" not in texts


def test_click_reception_and_modal_opening_are_left_in_log(caplog) -> None:
    service, _, _ = make()
    with caplog.at_level(logging.INFO, logger="slack_cli_agent.slack.secure_input"):
        service.handle(click())
    assert "보안 입력 버튼 클릭" in caplog.text and "보안 입력 모달 열림 : target=otp" in caplog.text


def test_if_the_button_message_cannot_be_changed_it_notifies_with_a_new_post() -> None:
    class UpdateFails(FakeClient):
        def chat_update(self, **kwargs: Any) -> dict[str, Any]:
            raise SlackClientError("x")

    client = UpdateFails()
    service = si.SecureInput(client, OWNER, save=lambda t, v: None, now=lambda: 1000.0)
    service.handle(submit())
    assert len(client.named("chat_postMessage")) == 1


def reveal_click(user: str = OWNER, value: str = "login|a@b.c|1600") -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "trigger_id": "T1",
        "channel": {"id": "D1"},
        "message": {"ts": "5.5", "thread_ts": "4.4"},
        "actions": [{"action_id": si.ACTION_REVEAL, "value": value}],
    }


def test_value_viewing_puts_the_value_only_in_the_modal_not_in_chat_or_log(monkeypatch, caplog) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make()
    with caplog.at_level(logging.DEBUG):
        service.handle(reveal_click())
    view = client.named("views_open")[0]["view"]
    assert SECRET in json.dumps(view, ensure_ascii=False)
    assert SECRET not in caplog.text
    assert all(SECRET not in json.dumps(kw, ensure_ascii=False) for n, kw in client.calls if n != "views_open")
    assert client.named("chat_update")


def test_value_viewing_is_opened_only_by_the_owner_and_not_after_expiry(monkeypatch) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make()
    service.handle(reveal_click(user="U_OTHER"))
    assert not client.named("views_open")
    service, client, _ = make(now=2000.0)
    service.handle(reveal_click())
    assert not client.named("views_open")
    assert client.named("chat_postEphemeral")


def test_closing_value_viewing_does_not_save() -> None:
    service, _, saved = make()
    ack = service.handle({
        "type": "view_submission", "user": {"id": OWNER},
        "view": {"callback_id": si.REVEAL_CALLBACK_ID},
    })
    assert ack is None and saved == []


VIEWER = "UVIEWER1"
RID = "a1b2c3d4e5f6a7b8c9d0"


def viewer_value(delete: int = 0, exp: int = 1600) -> str:
    return f"login|a@b.c|{exp}|{VIEWER}|{RID}|{delete}"


def make_reveal(tmp_path, now: float = 1000.0):
    client, deleted = FakeClient(), []
    service = si.SecureInput(
        client, OWNER, now=lambda: now, reveal_state_path=tmp_path / "reveal_state.json",
        delete=lambda t, p, a: deleted.append((t, p, a)),
    )
    return service, client, deleted


def test_the_designated_viewer_opens_the_modal_and_the_owner_does_not(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make_reveal(tmp_path)
    service.handle(reveal_click(user=OWNER, value=viewer_value()))
    assert not client.named("views_open")
    ephemeral = client.named("chat_postEphemeral")
    assert ephemeral and SECRET not in json.dumps(ephemeral, ensure_ascii=False)
    service.handle(reveal_click(user=VIEWER, value=viewer_value()))
    assert len(client.named("views_open")) == 1


def test_a_second_click_on_the_same_reveal_is_refused_without_the_value(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make_reveal(tmp_path)
    service.handle(reveal_click(user=VIEWER, value=viewer_value()))
    service.handle(reveal_click(user=VIEWER, value=viewer_value()))
    assert len(client.named("views_open")) == 1
    assert "이미 열람됨" in client.named("chat_postEphemeral")[-1]["text"]
    restarted, client2, _ = make_reveal(tmp_path)
    restarted.handle(reveal_click(user=VIEWER, value=viewer_value()))
    assert not client2.named("views_open")


def test_a_second_click_after_delete_after_is_refused_without_reading_the_keychain(
    monkeypatch, tmp_path
) -> None:
    store = {"login": SECRET}

    def read(t, p, a):
        if t not in store:
            raise RuntimeError("키체인 항목에 값이 없다")
        return store[t]

    monkeypatch.setattr(si, "read_from_keychain", read)
    service, client, _ = make_reveal(tmp_path)
    service._delete = lambda t, p, a: store.pop(t)
    service.handle(reveal_click(user=VIEWER, value=viewer_value(delete=1)))
    service.handle(reveal_click(user=VIEWER, value=viewer_value(delete=1)))
    assert len(client.named("views_open")) == 1
    assert "이미 열람됨" in client.named("chat_postEphemeral")[-1]["text"]


def test_the_used_mark_is_written_before_the_modal_opens(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make_reveal(tmp_path)
    seen = []
    client.views_open = lambda **kw: seen.append((tmp_path / "reveal_state.json").exists())
    service.handle(reveal_click(user=VIEWER, value=viewer_value()))
    assert seen == [True]


def test_an_expired_viewer_click_opens_nothing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, _ = make_reveal(tmp_path, now=2000.0)
    service.handle(reveal_click(user=VIEWER, value=viewer_value()))
    assert not client.named("views_open") and client.named("chat_postEphemeral")


def test_delete_after_removes_the_item_only_when_switched_on(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, client, deleted = make_reveal(tmp_path)
    service.handle(reveal_click(user=VIEWER, value=viewer_value(delete=0)))
    assert deleted == [] and len(client.named("views_open")) == 1
    service, client, deleted = make_reveal(tmp_path / "b")
    service.handle(reveal_click(user=VIEWER, value=viewer_value(delete=1)))
    assert deleted == [("login", si.DEFAULT_PREFIX, "a@b.c")]


def test_a_refused_click_does_not_delete(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(si, "read_from_keychain", lambda t, p, a: SECRET)
    service, _, deleted = make_reveal(tmp_path)
    service.handle(reveal_click(user=OWNER, value=viewer_value(delete=1)))
    assert deleted == []


def test_delete_from_keychain_calls_security_without_touching_the_real_keychain(monkeypatch) -> None:
    calls: list[Any] = []

    class Done:
        returncode = 0

    def fake_run(cmd: Any, **kw: Any) -> Done:
        calls.append(cmd)
        return Done()

    monkeypatch.setattr(kb, "require_backend", lambda: "security")
    monkeypatch.setattr(subprocess, "run", fake_run)
    si.delete_from_keychain("login", "bot", "a@b.c")
    assert calls == [[
        "/usr/bin/security", "delete-generic-password", "-s", "bot/login", "-a", "a@b.c",
    ]]


def test_the_reveal_button_carries_viewer_and_a_random_id() -> None:
    client = FakeClient()
    si.post_reveal(client, "D9", "", "login", viewer=VIEWER, delete_after=True)
    si.post_reveal(client, "D9", "", "login")
    values = [
        kw["blocks"][1]["elements"][0]["value"].split("|") for kw in client.named("chat_postMessage")
    ]
    assert values[0][3] == VIEWER and values[0][5] == "1" and values[1][3] == ""
    assert values[0][4] != values[1][4] and len(values[0][4]) >= 16


def test_posting_a_reveal_to_a_non_dm_channel_is_refused() -> None:
    import pytest

    client = FakeClient()
    with pytest.raises(ValueError):
        si.post_reveal(client, "C123", "", "login")
    assert not client.named("chat_postMessage")


WHAT = "부릉 AD 로그인 비밀번호"
WHY = "AD 에서 전 구성원 부서 조회"


def test_request_message_shows_what_why_and_keeps_the_not_in_chat_notice() -> None:
    blocks = si.request_blocks("example-ad", 1600.0, context=si.InputContext(WHAT, WHY))
    text = blocks[0]["text"]["text"]
    assert f"입력할 값 : {WHAT}" in text and f"용도 : {WHY}" in text
    assert "입력 값은 채팅에 남지 않음" in text
    assert blocks[1]["elements"][0]["value"].startswith("example-ad|1600|")


def test_post_request_puts_what_in_the_fallback_text_and_refuses_missing_context() -> None:
    import pytest

    client = FakeClient()
    si.post_request(client, "D1", "", "example-ad", context=si.InputContext(WHAT, WHY))
    assert WHAT in client.named("chat_postMessage")[0]["text"]
    for what, why in (("", WHY), (WHAT, ""), ("  ", WHY)):
        with pytest.raises(ValueError):
            si.post_request(client, "D1", "", "example-ad", context=si.InputContext(what, why))
    assert len(client.named("chat_postMessage")) == 1


def test_modal_shows_what_why_label_and_placeholder() -> None:
    value = si.request_blocks(
        "otp", 1600.0, context=si.InputContext(WHAT, WHY, "영문+숫자 12자")
    )[1]["elements"][0]["value"]
    assert len(value) <= 2000
    service, client, _ = make()
    service.handle(click(value=value))
    view = client.named("views_open")[0]["view"]
    section = view["blocks"][0]["text"]["text"]
    assert WHAT in section and WHY in section
    field = view["blocks"][1]
    assert field["label"] == {"type": "plain_text", "text": WHAT}
    assert field["element"]["placeholder"] == {"type": "plain_text", "text": "영문+숫자 12자"}


def test_modal_without_context_keeps_the_old_value_format_working() -> None:
    service, client, _ = make()
    service.handle(click())
    view = client.named("views_open")[0]["view"]
    assert view["blocks"][1]["label"]["text"] == "값"
    assert "placeholder" not in view["blocks"][1]["element"]


def test_long_context_is_clipped_to_slack_limits() -> None:
    long = "가" * 5000
    value = si.request_blocks("otp", 1600.0, context=si.InputContext(long, long, long))[1][
        "elements"
    ][0]["value"]
    assert len(value) <= 2000
    service, client, _ = make()
    service.handle(click(value=value))
    field = client.named("views_open")[0]["view"]["blocks"][1]
    assert len(field["label"]["text"]) <= 100
    assert len(field["element"]["placeholder"]["text"]) <= 150


def test_cli_requires_what_and_why() -> None:
    import argparse

    import pytest

    from slack_cli_agent.cli import SecureInputCommand

    parser = argparse.ArgumentParser()
    SecureInputCommand().add_command_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["otp"])
    with pytest.raises(SystemExit):
        parser.parse_args(["otp", "--what", WHAT])
    assert parser.parse_args(["otp", "--what", WHAT, "--why", WHY]).why == WHY
