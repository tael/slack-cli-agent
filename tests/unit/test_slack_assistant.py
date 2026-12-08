"""First greeting when the agent panel opens.

Slack sends assistant_thread_started on a new panel thread; without handling it the panel opens empty.
"""

from __future__ import annotations

from typing import Any

from slack_cli_agent.config.profile import AgentPrompt
from slack_cli_agent.slack.assistant import AssistantPanel


class FakeClient:
    def __init__(self, *, raise_on_prompts: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._raise = raise_on_prompts

    def assistant_threads_setSuggestedPrompts(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("prompts", kwargs))
        if self._raise:
            raise RuntimeError("슬랙이 거부했다")
        return {"ok": True}


def panel(
    client: FakeClient,
    replies: list[tuple[str, str, str]],
    *,
    greeting: str = "무엇을 도와드릴까요?",
    prompts: tuple[AgentPrompt, ...] = (),
) -> AssistantPanel:
    return AssistantPanel(
        client=client,
        reply=lambda channel, thread_ts, text: replies.append((channel, thread_ts, text)),
        greeting=greeting,
        prompts=prompts,
    )


def start_event(channel: str = "D1", thread_ts: str = "1.1") -> dict[str, Any]:
    return {
        "type": "assistant_thread_started",
        "assistant_thread": {
            "user_id": "U1",
            "context": {},
            "channel_id": channel,
            "thread_ts": thread_ts,
        },
    }


class TestFirstGuidance:
    def test_posts_guidance_in_thread(self) -> None:
        replies: list[tuple[str, str, str]] = []
        panel(FakeClient(), replies).thread_started(start_event())
        assert replies == [("D1", "1.1", "무엇을 도와드릴까요?")]

    def test_empty_guidance_phrase_posts_nothing(self) -> None:
        replies: list[tuple[str, str, str]] = []
        panel(FakeClient(), replies, greeting="").thread_started(start_event())
        assert replies == []

    def test_the_proposal_prompt_is_attached_to_that_thread(self) -> None:
        client = FakeClient()
        panel(
            client, [],
            prompts=(AgentPrompt(title="오늘 할 일", message="오늘 할 일을 알려줘"),),
        ).thread_started(start_event())
        assert client.calls[0][0] == "prompts"
        argument = client.calls[0][1]
        assert argument["channel_id"] == "D1"
        assert argument["thread_ts"] == "1.1"
        assert argument["prompts"] == [{"title": "오늘 할 일", "message": "오늘 할 일을 알려줘"}]

    def test_without_a_proposal_slack_is_not_called(self) -> None:
        """Sending an empty list also erases the default suggestions written in the manifest."""
        client = FakeClient()
        panel(client, []).thread_started(start_event())
        assert client.calls == []

    def test_guidance_remains_even_if_the_proposal_setup_fails(self) -> None:
        """The two are independent; if one failing kills event handling, the panel stays empty."""
        replies: list[tuple[str, str, str]] = []
        panel(
            FakeClient(raise_on_prompts=True), replies,
            prompts=(AgentPrompt(title="ㄱ", message="ㄴ"),),
        ).thread_started(start_event())
        assert replies == [("D1", "1.1", "무엇을 도와드릴까요?")]

    def test_event_with_unknown_slot_does_nothing(self) -> None:
        replies: list[tuple[str, str, str]] = []
        client = FakeClient()
        panel(client, replies).thread_started({"type": "assistant_thread_started"})
        assert replies == []
        assert client.calls == []
