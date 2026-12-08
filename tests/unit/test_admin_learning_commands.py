from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.admin.command import AdminContext
from slack_cli_agent.admin.learning_commands import (
    LearningApplyCommand,
    LearningRevertCommand,
    LearningShowCommand,
)
from slack_cli_agent.config.paths import StatePaths


class TestPathContract:
    def test_the_proposal_directory_and_knowledge_directory_exist(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("testbot", home=tmp_path)
        assert paths.proposals == paths.root / "proposals"
        assert paths.knowledge == paths.persona / "knowledge"

    def test_the_slot_learning_accumulates_differs_from_the_slot_humans_write(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("testbot", home=tmp_path)
        assert paths.learned == paths.persona / "learned"
        assert paths.learned != paths.knowledge

    def test_admin_command_apply_and_revert_look_at_learning_slot(self, tmp_path: Path) -> None:
        from slack_cli_agent.admin.learning_commands import _service

        ctx = context(tmp_path)
        service = _service(ctx)
        paths = StatePaths(ctx.profile.state_dir)
        assert service._applier._dir == paths.learned
        assert service._reverter._dir == paths.learned


def context(tmp_path: Path, text: str = "") -> AdminContext:
    from slack_cli_agent.auth.principal import Principal, TrustLevel
    from slack_cli_agent.config.channel import ChannelRegistry
    from slack_cli_agent.config.profile import EngineSpec, Profile

    paths = StatePaths.for_bot("testbot", home=tmp_path)
    paths.root.mkdir(parents=True, exist_ok=True)
    profile = Profile(
        name="testbot",
        display_name="테스트봇",
        primary_engine=EngineSpec(type="claude", binary=Path("/bin/true"), model="opus"),
        fallback_engine=None,
        state_dir=paths.root,
        work_root=tmp_path / "work",
        data_dir=tmp_path / "data",
        attach_dir=tmp_path / "attach",
        launch_label="test",
        owner_user_id="U1",
        troubleshoot_channel="C9",
    )
    return AdminContext(
        principal=Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=True),
        channel="C1",
        thread_ts="1.0",
        channels=ChannelRegistry(paths.channels),
        profile=profile,
        text=text,
    )


class TestLearningCommandAttached:
    @pytest.mark.parametrize(
        "command, body",
        [
            (LearningShowCommand, "학습 제안"),
            (LearningShowCommand, "학습제안"),
            (LearningShowCommand, "배운 거"),
            (LearningApplyCommand, "학습 반영"),
            (LearningApplyCommand, "학습반영"),
            (LearningApplyCommand, "배운 거 반영"),
            (LearningRevertCommand, "학습 되돌리기 2026-08-26"),
            (LearningRevertCommand, "학습되돌리기 2026-08-26"),
        ],
    )
    def test_accepts_source_alias(self, command, body: str) -> None:
        assert command().matches(body) is True

    def test_the_apply_command_does_not_hijack_the_proposal_command(self) -> None:
        assert LearningShowCommand().matches("배운 거 반영") is False


class TestActualBehavior:
    def test_without_a_proposal_it_answers_so(self, tmp_path: Path) -> None:
        result = LearningShowCommand().execute(context(tmp_path))
        assert "없어요" in result.message

    def test_the_proposal_is_read_and_shown(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("testbot", home=tmp_path)
        paths.proposals.mkdir(parents=True, exist_ok=True)
        (paths.proposals / "2026-08-26.json").write_text(
            json.dumps({"day": "2026-08-26", "channel_knowledge": {"일반": ["배포는 금요일에 안 한다"]}}),
            encoding="utf-8",
        )
        result = LearningShowCommand().execute(context(tmp_path))
        assert "배포는 금요일에 안 한다" in result.message

    def test_the_revert_extracts_the_date_from_the_body(self, tmp_path: Path) -> None:
        result = LearningRevertCommand().execute(context(tmp_path, "학습 되돌리기 2026-08-26"))
        assert "2026-08-26" in result.message

    def test_without_a_date_it_tells_the_form(self, tmp_path: Path) -> None:
        result = LearningRevertCommand().execute(context(tmp_path, "학습 되돌리기"))
        assert "날짜" in result.message


class TestRouterPutsBodyInContext:
    def test_a_command_can_read_the_body(self, tmp_path: Path) -> None:
        from slack_cli_agent.admin.router import AdminRouter

        router = AdminRouter([LearningRevertCommand()])
        result = router.dispatch("학습 되돌리기 2026-08-26", context(tmp_path))
        assert result is not None
        assert "2026-08-26" in result.message
