from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from slack_cli_agent.web.api import ApiRouter


class FakeProfiles:
    def __init__(self, data: dict[str, dict[str, object]], save_errors: list[str] | None = None) -> None:
        self._data = data
        self._save_errors = save_errors if save_errors is not None else []
        self.saved: tuple[str, Mapping[str, object]] | None = None

    def names(self) -> list[str]:
        return sorted(self._data)

    def read(self, name: str) -> dict[str, object]:
        return self._data[name]

    def save(self, name: str, data: Mapping[str, object]) -> list[str]:
        self.saved = (name, data)
        return self._save_errors


class FakeFileEditor:
    def __init__(self, files: dict[str, str]) -> None:
        self._files = files
        self.written: tuple[str, str] | None = None

    def names(self) -> list[str]:
        return sorted(self._files)

    def read(self, name: str) -> str:
        return self._files[name]

    def write(self, name: str, text: str) -> None:
        self.written = (name, text)
        self._files[name] = text


class FakeChannelEditor:
    def __init__(self, channels: list[dict[str, object]]) -> None:
        self._channels = channels
        self.updated: tuple[str, Mapping[str, object]] | None = None

    def list(self) -> list[dict[str, object]]:
        return self._channels

    def update(self, channel_id: str, changes: Mapping[str, object]) -> dict[str, object]:
        self.updated = (channel_id, changes)
        return {"channel_id": channel_id, **changes}


class FakeMetrics:
    def __init__(self, result: dict[str, object]) -> None:
        self._result = result
        self.calls: list[int] = []

    def collect(self, days: int) -> dict[str, object]:
        self.calls.append(days)
        return self._result


class FakeRoster:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def rows(self) -> list[dict[str, object]]:
        return self._rows


class Boom:
    def names(self) -> list[str]:
        raise RuntimeError("고장")


def make_router(
    *,
    profiles: FakeProfiles | None = None,
    channels: dict[str, FakeChannelEditor] | None = None,
    prompts: dict[str, FakeFileEditor] | None = None,
    knowledge: dict[str, FakeFileEditor] | None = None,
    learned: dict[str, FakeFileEditor] | None = None,
    metrics: dict[str, FakeMetrics] | None = None,
    roster: FakeRoster | None = None,
) -> ApiRouter:
    profiles = profiles if profiles is not None else FakeProfiles({"examplebot": {"name": "examplebot"}})
    channels = channels if channels is not None else {}
    prompts = prompts if prompts is not None else {}
    knowledge = knowledge if knowledge is not None else {}
    learned = learned if learned is not None else {}
    metrics = metrics if metrics is not None else {}
    roster = roster if roster is not None else FakeRoster([])
    return ApiRouter(
        profiles=profiles,
        channels_for=lambda bot: channels[bot],
        prompts_for=lambda bot: prompts[bot],
        knowledge_for=lambda bot: knowledge[bot],
        learned_for=lambda bot: learned[bot],
        metrics_for=lambda bot: metrics[bot],
        roster=roster,
    )


class TestPathVerdict:
    def test_an_unknown_path_is_404(self) -> None:
        router = make_router()
        res = router.handle("GET", "/api/없는경로", {}, None)
        assert res.status == 404

    def test_disallowed_method_is_405(self) -> None:
        router = make_router()
        res = router.handle("DELETE", "/api/health", {}, None)
        assert res.status == 405

    def test_healthcheck_is_200(self) -> None:
        router = make_router()
        res = router.handle("GET", "/api/health", {}, None)
        assert res.status == 200
        assert res.body == {"ok": True}


class TestBotRoster:
    def test_it_gives_a_one_line_state_for_every_bot(self) -> None:
        rows = [{"name": "asuka", "available": True}, {"name": "rei", "available": False}]
        router = make_router(roster=FakeRoster(rows))
        res = router.handle("GET", "/api/bots", {}, None)
        assert res.status == 200
        assert res.body == rows

    def test_non_get_is_405(self) -> None:
        router = make_router()
        assert router.handle("PUT", "/api/bots", {}, None).status == 405


class TestProfile:
    def test_it_produces_a_list(self) -> None:
        router = make_router(profiles=FakeProfiles({"b": {}, "a": {}}))
        res = router.handle("GET", "/api/profiles", {}, None)
        assert res.status == 200
        assert res.body == ["a", "b"]

    def test_reads_existing_profile(self) -> None:
        router = make_router(profiles=FakeProfiles({"examplebot": {"model": "sonnet-5"}}))
        res = router.handle("GET", "/api/profile/examplebot", {}, None)
        assert res.status == 200
        assert res.body == {"model": "sonnet-5"}

    def test_missing_profile_is_404(self) -> None:
        router = make_router(profiles=FakeProfiles({}))
        res = router.handle("GET", "/api/profile/없음", {}, None)
        assert res.status == 404

    def test_passing_validation_gives_200(self) -> None:
        profiles = FakeProfiles({"examplebot": {}}, save_errors=[])
        router = make_router(profiles=profiles)
        res = router.handle("PUT", "/api/profile/examplebot", {}, {"model": "opus-5"})
        assert res.status == 200
        assert profiles.saved == ("examplebot", {"model": "opus-5"})

    def test_validation_error_list_gives_400_and_the_list(self) -> None:
        profiles = FakeProfiles({"examplebot": {}}, save_errors=["model 이 없다"])
        router = make_router(profiles=profiles)
        res = router.handle("PUT", "/api/profile/examplebot", {}, {})
        assert res.status == 400
        assert res.body == {"errors": ["model 이 없다"]}

    @pytest.mark.parametrize("bad_body", [None, [1, 2], "문자열", 3])
    def test_returns_400_if_body_is_not_object(self, bad_body: Any) -> None:
        router = make_router()
        res = router.handle("PUT", "/api/profile/examplebot", {}, bad_body)
        assert res.status == 400


class TestChannel:
    def test_an_unknown_bot_is_404(self) -> None:
        router = make_router(profiles=FakeProfiles({"examplebot": {}}))
        res = router.handle("GET", "/api/channels/없는봇", {}, None)
        assert res.status == 404

    def test_emits_the_channel_list(self) -> None:
        editor = FakeChannelEditor([{"channel_id": "C1"}])
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            channels={"examplebot": editor},
        )
        res = router.handle("GET", "/api/channels/examplebot", {}, None)
        assert res.status == 200
        assert res.body == [{"channel_id": "C1"}]

    def test_updates_the_channel(self) -> None:
        editor = FakeChannelEditor([])
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            channels={"examplebot": editor},
        )
        res = router.handle("PUT", "/api/channels/examplebot/C1", {}, {"mode": "always"})
        assert res.status == 200
        assert res.body == {"channel_id": "C1", "mode": "always"}
        assert editor.updated == ("C1", {"mode": "always"})

    def test_channel_update_body_that_is_not_an_object_is_400(self) -> None:
        editor = FakeChannelEditor([])
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            channels={"examplebot": editor},
        )
        res = router.handle("PUT", "/api/channels/examplebot/C1", {}, "문자열")
        assert res.status == 400
        assert editor.updated is None


class TestPrompt:
    def test_an_unknown_bot_is_404(self) -> None:
        router = make_router(profiles=FakeProfiles({"examplebot": {}}))
        res = router.handle("GET", "/api/prompts/없는봇", {}, None)
        assert res.status == 404

    def test_emits_name_list(self) -> None:
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            prompts={"examplebot": FakeFileEditor({"greeting": "안녕"})},
        )
        res = router.handle("GET", "/api/prompts/examplebot", {}, None)
        assert res.status == 200
        assert res.body == ["greeting"]

    def test_reads_existing_prompt(self) -> None:
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            prompts={"examplebot": FakeFileEditor({"greeting": "안녕"})},
        )
        res = router.handle("GET", "/api/prompt/examplebot/greeting", {}, None)
        assert res.status == 200
        assert res.body == {"name": "greeting", "text": "안녕"}

    def test_missing_prompt_is_404(self) -> None:
        router = make_router(
            profiles=FakeProfiles({"examplebot": {}}),
            prompts={"examplebot": FakeFileEditor({})},
        )
        res = router.handle("GET", "/api/prompt/examplebot/없음", {}, None)
        assert res.status == 404

    def test_writes_the_prompt(self) -> None:
        editor = FakeFileEditor({})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), prompts={"examplebot": editor})
        res = router.handle("PUT", "/api/prompt/examplebot/greeting", {}, {"text": "새 인사"})
        assert res.status == 200
        assert editor.written == ("greeting", "새 인사")

    def test_missing_text_field_is_400(self) -> None:
        editor = FakeFileEditor({})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), prompts={"examplebot": editor})
        res = router.handle("PUT", "/api/prompt/examplebot/greeting", {}, {})
        assert res.status == 400
        assert editor.written is None


class TestKnowledge:
    def test_an_unknown_bot_is_404(self) -> None:
        router = make_router(profiles=FakeProfiles({"examplebot": {}}))
        res = router.handle("GET", "/api/knowledge/없는봇", {}, None)
        assert res.status == 404

    def test_reads_and_writes_existing_knowledge(self) -> None:
        editor = FakeFileEditor({"faq": "질문과 답"})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), knowledge={"examplebot": editor})

        res = router.handle("GET", "/api/knowledge/examplebot/faq", {}, None)
        assert res.status == 200
        assert res.body == {"name": "faq", "text": "질문과 답"}

        res = router.handle("PUT", "/api/knowledge/examplebot/faq", {}, {"text": "갱신"})
        assert res.status == 200
        assert editor.written == ("faq", "갱신")


class TestMetrics:
    def test_an_unknown_bot_is_404(self) -> None:
        router = make_router(profiles=FakeProfiles({"examplebot": {}}))
        res = router.handle("GET", "/api/state/없는봇", {}, None)
        assert res.status == 404

    def test_days_query_passed_as_integer(self) -> None:
        metrics = FakeMetrics({"generated_at": "2026-09-15"})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), metrics={"examplebot": metrics})
        res = router.handle("GET", "/api/state/examplebot", {"days": "14"}, None)
        assert res.status == 200
        assert metrics.calls == [14]

    def test_missing_days_query_uses_default_value(self) -> None:
        metrics = FakeMetrics({})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), metrics={"examplebot": metrics})
        router.handle("GET", "/api/state/examplebot", {}, None)
        assert metrics.calls == [7]

    def test_non_numeric_days_query_uses_default_value(self) -> None:
        metrics = FakeMetrics({})
        router = make_router(profiles=FakeProfiles({"examplebot": {}}), metrics={"examplebot": metrics})
        router.handle("GET", "/api/state/examplebot", {"days": "며칠"}, None)
        assert metrics.calls == [7]


class TestExceptionHandling:
    def test_handler_exception_does_not_go_out_and_is_500(self) -> None:
        router = make_router(profiles=Boom())  # type: ignore[arg-type]
        res = router.handle("GET", "/api/profiles", {}, None)
        assert res.status == 500
        assert "RuntimeError" in str(res.body)

    def test_a_metric_collection_exception_is_also_500(self) -> None:
        class BoomMetrics:
            def collect(self, days: int) -> dict[str, object]:
                raise ValueError("깨짐")

        router = make_router(profiles=FakeProfiles({"examplebot": {}}), metrics={"examplebot": BoomMetrics()})  # type: ignore[dict-item]
        res = router.handle("GET", "/api/state/examplebot", {}, None)
        assert res.status == 500


class TestEmptyBodyStorage:
    def test_file_editor_rejection_emits_400_and_reason(self) -> None:
        class rejecting_editor:
            def names(self) -> list[str]:
                return ["persona"]

            def read(self, name: str) -> str:
                return "본문"

            def write(self, name: str, text: str) -> None:
                raise ValueError("빈 본문은 저장하지 않는다")

        router = make_router(
            profiles=FakeProfiles({"examplebot": {"name": "examplebot"}}),
            prompts={"examplebot": rejecting_editor()},  # type: ignore[dict-item]
        )
        res = router.handle("PUT", "/api/prompt/examplebot/persona", {}, {"text": "   "})

        assert res.status == 400
        assert "빈 본문은 저장하지 않는다" in str(res.body)


class TestLearningKnowledgePath:
    def test_it_gives_a_list(self) -> None:
        router = make_router(learned={"examplebot": FakeFileEditor({"잡담": "쌓인 것"})})
        res = router.handle("GET", "/api/learned/examplebot", {}, None)
        assert res.status == 200
        assert res.body == ["잡담"]

    def test_gives_the_content(self) -> None:
        router = make_router(learned={"examplebot": FakeFileEditor({"잡담": "쌓인 것"})})
        res = router.handle("GET", "/api/learned/examplebot/잡담", {}, None)
        assert res.status == 200
        assert res.body == {"name": "잡담", "text": "쌓인 것"}

    def test_can_be_rewritten(self) -> None:
        editor = FakeFileEditor({"잡담": "쌓인 것"})
        router = make_router(learned={"examplebot": editor})
        res = router.handle("PUT", "/api/learned/examplebot/잡담", {}, {"text": "고친 것"})
        assert res.status == 200
        assert editor.read("잡담") == "고친 것"

    def test_list_differs_from_human_slot(self) -> None:
        router = make_router(
            knowledge={"examplebot": FakeFileEditor({"사람것": ""})},
            learned={"examplebot": FakeFileEditor({"학습것": ""})},
        )
        assert router.handle("GET", "/api/knowledge/examplebot", {}, None).body == ["사람것"]
        assert router.handle("GET", "/api/learned/examplebot", {}, None).body == ["학습것"]


class TestRequestEntryExitCheck:
    """DNS rebinding reaches 127.0.0.1 under another Host; a cross-site page can send a PUT."""

    def _guard(self):
        from slack_cli_agent.web.api import RequestGuard

        return RequestGuard("토큰값")

    @pytest.mark.parametrize("host", ["127.0.0.1:8787", "localhost:8787", "127.0.0.1", "LOCALHOST:1"])
    def test_read_from_an_allowed_host_passes(self, host: str) -> None:
        assert self._guard().check("GET", host, None) is None

    @pytest.mark.parametrize("host", ["evil.example:8787", "127.0.0.1.evil.example", "", None, "0.0.0.0:8787"])
    def test_disallowed_host_is_403(self, host: str | None) -> None:
        res = self._guard().check("GET", host, None)
        assert res is not None
        assert res.status == 403

    @pytest.mark.parametrize("token", [None, "", "다른값"])
    def test_write_returns_403_when_token_does_not_match(self, token: str | None) -> None:
        res = self._guard().check("PUT", "127.0.0.1:8787", token)
        assert res is not None
        assert res.status == 403

    def test_write_passes_when_token_matches(self) -> None:
        assert self._guard().check("PUT", "127.0.0.1:8787", "토큰값") is None
