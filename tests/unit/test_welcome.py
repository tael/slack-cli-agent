"""New-member welcome.

Only channels with "welcome": true in channels.json get a welcome post (as channel body)
on the join notice, once even if Slack sends the same join twice. For a missed join
notice, the owner's retroactive welcome command (channel plus users) posts the welcome after the fact.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.admin.command import AdminContext
from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.auth.policy import DEFAULT_EFFORT
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.slots import ThreadSlots
from slack_cli_agent.core.spawn import InlineTaskSpawner
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.tool_selection import ToolAccess
from slack_cli_agent.plugin.hooks import SlotUnavailable, event_callbacks
from slack_cli_agent.storage.database import Database
from slack_cli_agent.welcome.plugin import WelcomeCommand, WelcomePlugin
from slack_cli_agent.welcome.service import WelcomeService, example_line
from slack_cli_agent.welcome.store import WelcomeStore

CH = "C_WELCOME"
JOIN = {"type": "message", "subtype": "channel_join", "channel": CH, "user": "UNEW1", "ts": "1.1"}


class _Channels:
    def __init__(self, configs: dict[str, dict[str, Any]]) -> None:
        self._configs = {k: ChannelConfig.from_dict(k, v) for k, v in configs.items()}

    def get(self, channel_id: str) -> ChannelConfig | None:
        return self._configs.get(channel_id)


class _Client:
    def __init__(self, is_bot: bool = False) -> None:
        self._is_bot = is_bot

    def users_info(self, user: str) -> dict[str, Any]:
        return {"user": {"is_bot": self._is_bot, "profile": {"real_name": "새 사람", "title": "엔지니어"}}}


class _Publisher:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str, bool]] = []

    def post(self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False) -> str | None:
        self.posts.append((channel, thread_ts, text, flat))
        return "9.9"


@contextmanager
def _free() -> Iterator[None]:
    yield


@contextmanager
def _busy() -> Iterator[None]:
    raise SlotUnavailable("no slot")
    yield


def _response(body: str, ok: bool = True) -> EngineResponse:
    return EngineResponse(ok=ok, body=body, session_id=None, model_actual=None, elapsed=0.0, turns=None, usage=None)


def _service(tmp_path: Path, *, bodies: list[EngineResponse] | None = None, is_bot: bool = False,
             configs: dict[str, dict[str, Any]] | None = None) -> tuple[WelcomeService, _Publisher, list[str]]:
    prompts: list[str] = []
    replies = list(bodies or [_response("<@UNEW1> 님 반갑습니다. 와 주셔서 고맙습니다.")] * 5)

    def run(prompt: str) -> EngineResponse:
        prompts.append(prompt)
        return replies.pop(0)

    publisher = _Publisher()
    service = WelcomeService(
        store=WelcomeStore(Database(tmp_path / "state.db")),
        client=_Client(is_bot),
        channels=_Channels(configs or {CH: {"name": "잡담", "mode": "chat", "welcome": True}}),
        publisher=publisher,
        run=run,
        template=lambda: "채널 <<CHANNEL_NAME>> <<CHANNEL_INTRO>> <@<<USER>>> <<PROFILE>>\n<<RECENT>>",
        self_user_id=lambda: "U_BOT",
    )
    return service, publisher, prompts


def _plugin(service: WelcomeService, configs: dict[str, dict[str, Any]] | None = None) -> WelcomePlugin:
    return WelcomePlugin(_Channels(configs or {CH: {"welcome": True}}), lambda: service)


class _Policy:
    def principal_for(self, channel: str, user: str) -> Principal:
        return Principal(user_id=user, channel=channel, trust=TrustLevel.GENERAL, is_direct_message=False)

    def accepts_request(self, principal: Principal) -> bool:
        return False


def _dispatch(plugin: WelcomePlugin, event: dict[str, Any], slots: ThreadSlots | None = None) -> None:
    for event_type, callback in event_callbacks(
        [plugin], InlineTaskSpawner(), slots or ThreadSlots(1), 0.01, policy=_Policy(),
        self_user_id=lambda: "U_BOT",
    ):
        assert event_type == "message"
        callback(event)


def test_welcomes_once_with_channel_body_on_join_notification(tmp_path: Path) -> None:
    service, publisher, prompts = _service(tmp_path)
    _dispatch(_plugin(service), JOIN)

    assert len(publisher.posts) == 1
    channel, thread_ts, text, flat = publisher.posts[0]
    assert (channel, thread_ts, flat) == (CH, "", True)
    assert "UNEW1" in text
    # # The channel name and character and the profile are carried in the prompt
    assert "잡담" in prompts[0] and "수다" in prompts[0] and "엔지니어" in prompts[0]


def test_same_join_arriving_twice_is_posted_once(tmp_path: Path) -> None:
    service, publisher, _ = _service(tmp_path)
    plugin = _plugin(service)
    _dispatch(plugin, JOIN)
    # # A Slack resend has the same ts; the same join over another socket connection can have a different ts
    _dispatch(plugin, {**JOIN, "ts": "1.2"})
    assert len(publisher.posts) == 1


def test_skips_a_channel_without_welcome_enabled_and_other_messages(tmp_path: Path) -> None:
    service, publisher, _ = _service(tmp_path)
    _dispatch(_plugin(service, {CH: {"welcome": "yes"}}), JOIN)
    _dispatch(_plugin(service), {**JOIN, "subtype": None, "text": "안녕"})
    _dispatch(_plugin(service), {**JOIN, "channel": "C_OTHER"})
    assert publisher.posts == []


def test_does_not_welcome_join_of_bot_and_itself(tmp_path: Path) -> None:
    service, publisher, _ = _service(tmp_path, is_bot=True)
    _dispatch(_plugin(service), JOIN)
    _dispatch(_plugin(service), {**JOIN, "user": "U_BOT"})
    assert publisher.posts == []


def test_clears_display_mark_when_text_cannot_be_made_so_it_welcomes_again_next_time(tmp_path: Path) -> None:
    service, publisher, _ = _service(
        tmp_path, bodies=[_response("", ok=False), _response("[[침묵]]"), _response("<@UNEW1> 반가워요")],
    )
    plugin = _plugin(service)
    for ts in ("1.1", "1.2", "1.3"):
        _dispatch(plugin, {**JOIN, "ts": ts})
    assert len(publisher.posts) == 1


def test_recent_welcome_openers_are_loaded_per_channel_into_next_prompt(tmp_path: Path) -> None:
    service, _, prompts = _service(tmp_path, bodies=[
        _response("<@UNEW1> 님 어서 오세요 #잡담 에!"), _response("두 번째"),
    ])
    service.welcome(CH, "UNEW1", _free)
    service.welcome(CH, "UTWO2", _free)
    assert "어서 오세요 이 채널 에!" in prompts[1]
    assert "UNEW1" not in prompts[1].split("\n", 1)[1]
    assert example_line("<@U1> 안녕 <#C1|잡담>\n둘째 줄", "잡담") == "안녕 이 채널"


def test_no_slot_queues_into_catchup_queue_and_job_welcomes_again(tmp_path: Path) -> None:
    service, publisher, _ = _service(tmp_path)
    plugin = _plugin(service)
    slots = ThreadSlots(1)
    held = slots.acquire(timeout=0)
    _dispatch(plugin, JOIN, slots)
    assert publisher.posts == []
    slots.release(held)

    (job,) = plugin.background_jobs()
    with pytest.raises(SlotUnavailable):
        job.run(_busy)
    assert publisher.posts == []
    job.run(_free)
    assert len(publisher.posts) == 1
    job.run(_free)
    assert len(publisher.posts) == 1


def _ctx(trust: TrustLevel, text: str, channels: Any) -> AdminContext:
    principal = Principal(user_id="U_X", channel=CH, trust=trust, is_direct_message=False)
    return AdminContext(principal=principal, channel=CH, thread_ts="", channels=channels,
                        profile=None, text=text)  # type: ignore[arg-type]


def test_retroactive_welcome_command_is_owner_only_and_queued(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    (command,) = _plugin(service).admin_commands()
    assert isinstance(command, WelcomeCommand)
    assert command.required_trust is TrustLevel.OWNER
    assert command.matches("환영 <#CXXX1|잡담> <@UAAA1>")
    assert not command.matches("환영 인사 좀 써 줘 <@UAAA1>")
    assert not command.matches("환영")

    channels = _Channels({"CXXX1": {"name": "잡담", "welcome": True}})
    result = command.execute(_ctx(TrustLevel.OWNER, "환영 <#CXXX1|잡담> <@UAAA1> <@UBBB2>", channels))
    assert result.applied and "2명" in result.message
    assert service.store.take_request() == ("CXXX1", "UAAA1")
    assert service.store.take_request() == ("CXXX1", "UBBB2")
    assert service.store.take_request() is None


def test_a_welcome_greeting_without_a_channel_is_not_intercepted_by_admin_command(tmp_path: Path) -> None:
    # # When an ordinary member greets a newcomer with the welcome command form, it must
    # # fall through to an ordinary request, not a permission refusal.
    service, _, _ = _service(tmp_path)
    router = AdminRouter(_plugin(service).admin_commands())
    ctx = _ctx(TrustLevel.GENERAL, "", _Channels({}))
    assert router.dispatch("환영 <@UNEW1>", ctx) is None
    assert router.dispatch("환영 <@UNEW1> <@UNEW2>", ctx) is None


def test_a_channel_without_welcome_enabled_gets_no_retroactive_welcome(tmp_path: Path) -> None:
    service, publisher, _ = _service(tmp_path)
    (command,) = _plugin(service).admin_commands()
    channels = _Channels({"COFF1": {"name": "업무"}})
    result = command.execute(_ctx(TrustLevel.OWNER, "환영 <#COFF1> <@UAAA1>", channels))
    assert not result.applied
    assert service.store.take_request() is None
    # # A request left on a channel that was turned off after being on is not posted either
    service.store.request("COFF1", "UAAA1")
    service.store.request("D_OWNER", "UAAA1")
    service.drain(_free)
    assert publisher.posts == []


def test_application_wires_welcome_via_hook_and_admin_command(tmp_path: Path) -> None:
    profile = write_profile(tmp_path)
    app = Application(profile, FakeSlackClient(), plugins=[])
    assert app.plugins == ()
    names = {c.name for c in app._admin_router()._commands}
    assert "welcome" in names
    assert any(r.name == "welcome:retro" for r in app.plugin_job_runners("worker"))
    assert app.plugin_job_runners("ingress") == []
    assert app.welcome_service() is app.welcome_service()
    # # The tools a welcome turn really gets are the read-only list. It is the only boundary
    # # of a turn any joiner can open, so look at the value the caller holds, not a computed formula
    caller = app._welcome_caller
    assert caller is not None
    selection = caller._tools
    assert selection.access is ToolAccess.ALLOWLIST
    readonly = app.tool_policy().tool_list_for(
        Principal(user_id=profile.owner_user_id, channel="", trust=TrustLevel.OWNER, is_direct_message=False),
        readonly=True,
    )
    assert selection.names == tuple(readonly)
    assert not {"Bash", "Edit", "Write"} & set(selection.names)
    assert caller.model == profile.primary_engine.model
    assert caller.effort == DEFAULT_EFFORT
    assert "<<USER>>" in (Path(__file__).parents[2] / "src/slack_cli_agent/assets/prompts/welcome.md").read_text()
