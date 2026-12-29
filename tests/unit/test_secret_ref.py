"""Indirect references keep secrets out of the profile.

MCP server env is the only place a profile carries credentials, and the load-time
token check exempts it, so plaintext there would persist in the file the web
console reads and re-saves.
"""

from __future__ import annotations

import traceback
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import McpServerSpec
from slack_cli_agent.config.secret_ref import resolve_mapping
from slack_cli_agent.core.errors import ConfigError


class TestNotationParsing:
    def test_ordinary_value_is_left_as_is(self) -> None:
        assert resolve_mapping({"API_BASE": "https://x"}, where="서버 a") == {"API_BASE": "https://x"}

    def test_uses_that_value_when_pointing_to_the_environment_variable(self) -> None:
        result = resolve_mapping(
            {"GITHUB_TOKEN": "${env:GH}"}, where="서버 a", environ={"GH": "값"}
        )
        assert result == {"GITHUB_TOKEN": "값"}

    def test_pointing_at_file_uses_its_content(self, tmp_path: Path) -> None:
        path = tmp_path / "gh"
        path.write_text("값\n", encoding="utf-8")
        result = resolve_mapping({"GITHUB_TOKEN": f"${{file:{path}}}"}, where="서버 a")
        assert result == {"GITHUB_TOKEN": "값"}

    def test_missing_env_var_fails_citing_reason_and_slot(self) -> None:
        with pytest.raises(ConfigError) as exc:
            resolve_mapping({"GITHUB_TOKEN": "${env:없음}"}, where="서버 a", environ={})
        assert "서버 a" in str(exc.value)
        assert "GITHUB_TOKEN" in str(exc.value)

    def test_missing_file_also_fails(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            resolve_mapping({"T": f"${{file:{tmp_path / '없음'}}}"}, where="서버 a")

    def test_undecodable_file_fails_without_its_content(self, tmp_path: Path) -> None:
        path = tmp_path / "gh"
        path.write_text("DUMMY-SECRET-123", encoding="utf-16")
        with pytest.raises(ConfigError) as exc:
            resolve_mapping({"T": f"${{file:{path}}}"}, where="서버 a")
        assert "UTF-8" in str(exc.value)
        rendered = "".join(traceback.format_exception(exc.value))
        assert "UnicodeDecodeError" not in rendered
        assert "xff" not in rendered

    def test_treats_empty_value_same_as_not_found(self, tmp_path: Path) -> None:
        path = tmp_path / "gh"
        path.write_text("\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            resolve_mapping({"T": f"${{file:{path}}}"}, where="서버 a")

    def test_notation_in_the_middle_of_a_value_is_not_interpreted(self) -> None:
        source = {"U": "https://x/${env:GH}"}
        assert resolve_mapping(source, where="서버 a", environ={"GH": "값"}) == source


class TestFromServerSettings:
    def test_resolves_both_env_and_headers(self) -> None:
        server = McpServerSpec.from_dict(
            "깃허브",
            {"command": "x", "env": {"T": "${env:GH}"}, "headers": {"H": "${env:GH}"}},
        )
        assert server.resolved_env(environ={"GH": "값"}) == {"T": "값"}
        assert server.resolved_headers(environ={"GH": "값"}) == {"H": "값"}

    def test_failure_message_says_which_server(self) -> None:
        server = McpServerSpec.from_dict("깃허브", {"command": "x", "env": {"T": "${env:없음}"}})
        with pytest.raises(ConfigError) as exc:
            server.resolved_env(environ={})
        assert "깃허브" in str(exc.value)
