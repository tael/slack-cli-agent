"""The main may Read the images attached to the current request, and nothing else."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch
from slack_cli_agent.guard.pretool import main_direct_guard as guard

DELEGATING = {"AGENT_DELEGATION": "lookup,handoff", "PLAN_GATE": "3"}


@pytest.fixture
def current(tmp_path: Path) -> Path:
    where = tmp_path.resolve() / "attachments" / "1700000001.000100"
    where.mkdir(parents=True)
    for name in ("shot.PNG", "notes.txt", "other.png"):
        (where / name).write_bytes(b"x")
    return where


def _env(*paths: Path) -> dict[str, str]:
    files = [{"local_path": str(path)} for path in paths]
    return {**DELEGATING, guard.ATTACHED_IMAGES_ENV: guard.attached_images_value(files)}


def _check(env: dict[str, str], path: object, tool: str = "Read") -> hookkit.GuardResult | None:
    key = {"Read": "file_path", "Bash": "command"}.get(tool, "path")
    return guard.check(hookkit.Call({"tool_name": tool, "tool_input": {key: str(path)}}, env))


class TestAttachedImageReadPasses:
    def test_attached_image_passes(self, current: Path) -> None:
        assert _check(_env(current / "shot.PNG"), current / "shot.PNG") is None

    def test_passes_the_whole_dispatch_chain(self, current: Path, tmp_path: Path) -> None:
        transcript = tmp_path / "s.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "이 화면 뭐야"}}), encoding="utf-8",
        )
        env = {**_env(current / "shot.PNG"), "SCA_STATE_DIR": str(tmp_path / "state")}
        data: dict[str, Any] = {
            "tool_name": "Read", "tool_input": {"file_path": str(current / "shot.PNG")},
            "transcript_path": str(transcript), "session_id": "s1", "tool_use_id": "t1",
        }
        reply = hookkit.run_guards(dispatch.guards(), hookkit.Call(data, env))
        assert "permissionDecision" not in (reply or {}).get("hookSpecificOutput", {})
        log = tmp_path / "state" / hookkit.GUARD_LOG_FILE
        assert not log.exists() or '"deny"' not in log.read_text(encoding="utf-8")


class TestEverythingElseStaysDenied:
    def test_sibling_image_not_attached(self, current: Path) -> None:
        assert _check(_env(current / "shot.PNG"), current / "other.png") is not None

    def test_attached_file_that_is_not_an_image(self, current: Path) -> None:
        assert _check(_env(current / "notes.txt"), current / "notes.txt") is not None

    def test_other_requests_attachment(self, current: Path) -> None:
        earlier = current.parent / "1600000000.000100"
        earlier.mkdir()
        (earlier / "shot.PNG").write_bytes(b"x")
        assert _check(_env(current / "shot.PNG"), earlier / "shot.PNG") is not None

    def test_dot_segments_even_when_they_resolve_to_the_file(self, current: Path) -> None:
        path = f"{current}/../{current.name}/shot.PNG"
        assert _check(_env(current / "shot.PNG"), path) is not None

    def test_traversal_to_another_file(self, current: Path) -> None:
        assert _check(_env(current / "shot.PNG"), f"{current}/shot.PNG/../../../secret.png") is not None

    def test_relative_path(self, current: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(current)
        assert _check(_env(current / "shot.PNG"), "shot.PNG") is not None

    def test_symlink_that_points_at_the_attached_image_from_elsewhere_is_the_same_file(
        self, current: Path, tmp_path: Path,
    ) -> None:
        link = tmp_path / "link.png"
        link.symlink_to(current / "shot.PNG")
        assert _check(_env(current / "shot.PNG"), link) is None

    def test_attached_path_swapped_for_a_symlink_to_another_file(self, current: Path, tmp_path: Path) -> None:
        env = _env(current / "shot.PNG")
        target = tmp_path / "private.png"
        target.write_bytes(b"x")
        (current / "shot.PNG").unlink()
        os.symlink(target, current / "shot.PNG")
        assert _check(env, current / "shot.PNG") is not None

    def test_symlink_inside_the_attachment_dir(self, current: Path, tmp_path: Path) -> None:
        target = tmp_path / "private.png"
        target.write_bytes(b"x")
        (current / "escape.png").symlink_to(target)
        assert _check(_env(current / "shot.PNG"), current / "escape.png") is not None

    @pytest.mark.parametrize("tool", ["Bash", "Grep", "Glob", "Write", "Edit"])
    def test_other_tools_on_the_attached_image(self, current: Path, tool: str) -> None:
        assert _check(_env(current / "shot.PNG"), current / "shot.PNG", tool) is not None

    @pytest.mark.parametrize("raw", [None, "", "not json", "{}", '"/a.png"', "[1, null]"])
    def test_missing_or_malformed_list(self, current: Path, raw: str | None) -> None:
        env = dict(DELEGATING) if raw is None else {**DELEGATING, guard.ATTACHED_IMAGES_ENV: raw}
        assert _check(env, current / "shot.PNG") is not None


class TestTurnEnv:
    def _sent(self, files: tuple[dict[str, str], ...]) -> str:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(files=files))
        return str(parts["runner"].calls[0].engine_env[guard.ATTACHED_IMAGES_ENV])

    def test_names_only_this_requests_images(self) -> None:
        files = (
            {"name": "a.png", "local_path": "/a/1/a.png"},
            {"name": "b.pdf", "local_path": "/a/1/b.pdf"},
            {"name": "c.png"},
        )
        assert json.loads(self._sent(files)) == ["/a/1/a.png"]

    def test_is_blanked_without_attachments_so_nothing_is_inherited(self) -> None:
        assert self._sent(()) == ""

    def test_reaches_the_claude_process(self) -> None:
        env = ClaudeEnvironmentPolicy("bot").build({guard.ATTACHED_IMAGES_ENV: '["/a/1/a.png"]'})
        assert env[guard.ATTACHED_IMAGES_ENV] == '["/a/1/a.png"]'
