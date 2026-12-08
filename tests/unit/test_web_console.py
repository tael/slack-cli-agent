"""Assembly test: the whole console stands up from one profile search path.

Each part's behaviour is its own test's job; a part left unwired shows only empty values.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from slack_cli_agent.web.console import WebConsole

PROFILE = {
    "name": "example",
    "display_name": "예시봇",
    "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
    "owner_user_id": "U1",
    "troubleshoot_channel": "C1",
}


def write_profile(profiles: Path, state: Path) -> None:
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "example.json").write_text(
        json.dumps({**PROFILE, "state_dir": str(state)}), encoding="utf-8"
    )


def make_console(tmp_path: Path) -> WebConsole:
    write_profile(tmp_path / "profiles", tmp_path / "state")
    return WebConsole([tmp_path / "profiles"])


class Test_assembly:
    def test_profile_list_comes_from_the_search_path(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        res = console.router().handle("GET", "/api/profiles", {}, None)
        assert res.status == 200
        assert res.body == ["example"]

    def test_prompt_editor_looks_at_that_bots_state_directory(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        prompts = tmp_path / "state" / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "persona.md").write_text("페르소나", encoding="utf-8")

        res = console.router().handle("GET", "/api/prompts/example", {}, None)

        assert res.status == 200
        assert res.body == ["persona"]

    def test_files_learning_accumulated_are_read_in_a_different_slot(self, tmp_path: Path) -> None:
        """Exposing only the human-written dir leaves wrongly learned lines undeletable."""
        console = make_console(tmp_path)
        learned = tmp_path / "state" / "persona" / "learned"
        learned.mkdir(parents=True)
        (learned / "잡담.md").write_text("쌓인 것", encoding="utf-8")

        res = console.router().handle("GET", "/api/learned/example", {}, None)

        assert res.body == ["잡담"]
        assert console.router().handle("GET", "/api/knowledge/example", {}, None).body == []

    def test_the_knowledge_editor_looks_under_the_persona(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        knowledge = tmp_path / "state" / "persona" / "knowledge"
        knowledge.mkdir(parents=True)
        (knowledge / "잡담.md").write_text("확정 사실", encoding="utf-8")

        res = console.router().handle("GET", "/api/knowledge/example", {}, None)

        assert res.body == ["잡담"]

    def test_reads_channel_list_from_that_bot_channels_json(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        state = tmp_path / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "channels.json").write_text(
            json.dumps({"C9": {"name": "잡담", "mode": "default"}}), encoding="utf-8"
        )

        res = console.router().handle("GET", "/api/channels/example", {}, None)

        assert res.status == 200
        rows = cast(list[dict[str, Any]], res.body)
        assert [row["channel_id"] for row in rows] == ["C9"]

    def test_the_metrics_are_gathered_with_that_bots_profile(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        res = console.router().handle("GET", "/api/state/example", {"days": "1"}, None)
        assert res.status == 200
        assert cast(dict[str, Any], res.body)["bot"]["name"] == "example"

    def test_bot_roster_yields_every_profile(self, tmp_path: Path) -> None:
        """The bot picker reads this; the metrics response carries only the selected bot."""
        console = make_console(tmp_path)
        profiles = tmp_path / "profiles"
        (profiles / "another.json").write_text(
            json.dumps({**PROFILE, "name": "another", "state_dir": str(tmp_path / "state2")}),
            encoding="utf-8",
        )

        res = console.router().handle("GET", "/api/bots", {}, None)

        assert res.status == 200
        assert isinstance(res.body, list)
        assert [row["name"] for row in res.body] == ["another", "example"]

    def test_saving_the_profile_changes_the_file(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        data = {**PROFILE, "state_dir": str(tmp_path / "state"), "display_name": "새이름"}

        res = console.router().handle("PUT", "/api/profile/example", {}, data)

        assert res.status == 200
        saved = json.loads((tmp_path / "profiles" / "example.json").read_text(encoding="utf-8"))
        assert saved["display_name"] == "새이름"

    def test_binds_server_only_to_127_0_0_1(self, tmp_path: Path) -> None:
        """Metrics carry raw questions, answers and cost: no other machine may reach them."""
        console = make_console(tmp_path)
        server = console.server(port=0)
        server.start()
        try:
            assert server.bound_address[0] == "127.0.0.1"
        finally:
            server.stop()


class TestSlugMigrationAlsoAppliesToWeb:
    """Hooking the rename callback only in application.py leaves web renames on the old name."""

    def test_renaming_on_web_moves_learned_knowledge_along(self, tmp_path: Path) -> None:
        console = make_console(tmp_path)
        state = tmp_path / "state"
        learned = state / "persona" / "learned"
        learned.mkdir(parents=True)
        (learned / "C9.md").write_text("배운 것", encoding="utf-8")
        state.mkdir(parents=True, exist_ok=True)
        (state / "channels.json").write_text(
            json.dumps({"C9": {"name": "C9", "mode": "default"}}), encoding="utf-8"
        )

        res = console.router().handle("PUT", "/api/channels/example/C9", {}, {"name": "잡담"})

        assert res.status == 200
        assert (learned / "잡담.md").read_text(encoding="utf-8") == "배운 것"
        assert not (learned / "C9.md").exists()
