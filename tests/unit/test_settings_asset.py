"""Bundled engine settings template and the command that installs it.

Settings are operational files absent from the repo; without them the engine runs with an
empty fragment and no permissions.deny applies. These tests check that the template passes
load_settings_file shape validation and that deny survives the merge.

The original runtime/bot-settings*.json must not be reused: its PreToolUse hook calls
progress_hook.py at a fixed path with no args, while this version attaches a progress hook
per request, so both would run.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.claude import progress_hook_settings
from slack_cli_agent.engine.claude_settings import load_settings_file, merge_settings

_REPO = Path(__file__).resolve().parents[2]
_ASSET_DIR = _REPO / "src" / "slack_cli_agent" / "assets" / "engine"

_SPEC = importlib.util.spec_from_file_location(
    "install_settings", _REPO / "tools" / "install-settings.py"
)
assert _SPEC and _SPEC.loader
install_settings = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(install_settings)

common = "settings-claude.json"
general = "settings-claude.general.json"
owner = "settings-claude.owner.json"
trust = "settings-claude.trusted.json"
operator_full_access = "settings-claude.operator_full.json"

_nonblocking_overlay = (owner, trust, operator_full_access)


class TestSampleContents:
    @pytest.mark.parametrize("name", [common, general, owner, trust, operator_full_access])
    def test_it_passes_the_shape_validation(self, name: str) -> None:
        assert isinstance(load_settings_file(_ASSET_DIR / name), dict)

    def test_common_file_has_no_blanket_tool_block(self) -> None:
        deny = load_settings_file(_ASSET_DIR / common)["permissions"]["deny"]
        assert not {"Bash", "Edit", "Write", "NotebookEdit"} & set(deny)

    def test_general_overlay_blocks_only_four_tools(self) -> None:
        exemplar = load_settings_file(_ASSET_DIR / general)
        assert exemplar == {
            "permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit", "Read(~/.claude/**)"]}
        }

    @pytest.mark.parametrize("name", _nonblocking_overlay)
    def test_an_overlay_that_does_not_block_tools_does_not_block_the_four_tools(self, name: str) -> None:
        exemplar = load_settings_file(_ASSET_DIR / name)
        deny = set((exemplar.get("permissions") or {}).get("deny") or [])
        assert not {"Bash", "Edit", "Write", "NotebookEdit"} & deny

    def test_owner_overlay_blocks_only_credentials(self) -> None:
        deny = load_settings_file(_ASSET_DIR / owner)["permissions"]["deny"]
        assert any("Keychain" in item for item in deny)
        assert any("token" in item for item in deny)
        assert any("secret" in item for item in deny)

    def test_trust_and_operator_full_authority_overlay_only_block_claude_directory(self) -> None:
        """Blocking ~/.claude reads in the common layer would also block the owner's session
        records and memory (an overlay cannot remove a deny), so it lives in the non-owner overlays."""
        for name in (trust, operator_full_access):
            assert load_settings_file(_ASSET_DIR / name) == {
                "permissions": {"deny": ["Read(~/.claude/**)"]}
            }

    def test_claude_directory_read_only_by_owner_and_all_credentials_blocked(self) -> None:
        common_copy = load_settings_file(_ASSET_DIR / common)
        common_deny = common_copy["permissions"]["deny"]
        assert "Read(~/.claude/**)" not in common_deny
        assert "Read(~/.claude/.credentials.json)" in common_deny
        for name in (general, trust, operator_full_access):
            merged_copy = merge_settings(common_copy, load_settings_file(_ASSET_DIR / name))
            assert "Read(~/.claude/**)" in merged_copy["permissions"]["deny"]
        owner_merged_copy = merge_settings(common_copy, load_settings_file(_ASSET_DIR / owner))
        assert "Read(~/.claude/**)" not in owner_merged_copy["permissions"]["deny"]
        assert "Read(~/.claude/.credentials.json)" in owner_merged_copy["permissions"]["deny"]

    def test_does_not_put_a_hook(self) -> None:
        for name in (common, general, owner, trust, operator_full_access):
            assert "hooks" not in load_settings_file(_ASSET_DIR / name)

    def test_there_are_no_organization_specific_values(self) -> None:
        for name in (common, general, owner, trust, operator_full_access):
            assert "/Users/" not in (_ASSET_DIR / name).read_text(encoding="utf-8")


class TestPermissionPathNotation:
    def test_under_home_is_written_with_a_tilde(self) -> None:
        notation = install_settings.permission_path(Path("/home/example/.shinji"), Path("/home/example"))
        assert notation == "~/.shinji"

    def test_outside_home_is_a_double_slash_absolute_path(self) -> None:
        notation = install_settings.permission_path(Path("/srv/shinji"), Path("/home/example"))
        assert notation == "//srv/shinji"


class TestInstallation:
    def test_makes_five_samples_in_state_directory(self, tmp_path: Path) -> None:
        created_item, skipped_item = install_settings.install(tmp_path / ".shinji", home=tmp_path)
        assert [p.name for p in created_item] == [common, general, trust, owner, operator_full_access]
        assert skipped_item == []

    def test_does_not_overwrite_existing_file(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        (state / "engine").mkdir(parents=True)
        production_files = state / "engine" / common
        production_files.write_text('{"permissions": {"deny": ["Read(//etc/**)"]}}', encoding="utf-8")
        created_item, skipped_item = install_settings.install(state, home=tmp_path)
        assert production_files in skipped_item
        assert production_files not in created_item
        assert json.loads(production_files.read_text(encoding="utf-8"))["permissions"]["deny"] == [
            "Read(//etc/**)"
        ]

    def test_placeholder_becomes_state_path(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        deny = load_settings_file(state / "engine" / common)["permissions"]["deny"]
        assert "Read(~/.shinji/credentials.json)" in deny
        assert not any(install_settings.PLACEHOLDER in item for item in deny)

    def test_an_unknown_engine_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            install_settings.install(tmp_path / ".shinji", engine="codex", home=tmp_path)


class TestMergedResult:
    def test_general_request_has_four_tools_blocked(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        merged_item = merge_settings(
            load_settings_file(state / "engine" / common),
            load_settings_file(state / "engine" / general),
            progress_hook_settings(tmp_path / "progress.log"),
        )
        permission = merged_item["permissions"]
        assert permission["defaultMode"] == "dontAsk"
        assert {"Bash", "Edit", "Write", "NotebookEdit"} <= set(permission["deny"])
        assert "Read(~/.ssh/**)" in permission["deny"]
        assert len(merged_item["hooks"]["PreToolUse"]) == 1

    def test_owner_request_has_no_tool_block_so_tools_are_open(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        overlay = load_settings_file(state / "engine" / owner)
        merged_item = merge_settings(load_settings_file(state / "engine" / common), overlay)
        assert "Bash" not in merged_item["permissions"]["deny"]
        assert any("token" in item for item in merged_item["permissions"]["deny"])

    def test_broken_operational_files_are_not_silently_passed_over(self, tmp_path: Path) -> None:
        broken_item = tmp_path / "settings-claude.json"
        broken_item.write_text('{"permissions": {"deny": {}}}', encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(broken_item)


class TestTrickyPaths:
    """Placeholders must be substituted per value; splicing into raw text breaks JSON on
    quotes, backslashes and newlines.
    """

    @pytest.mark.parametrize(
        "name",
        [
            '.shi"nji',
            ".shi\\nji",
            ".shi\nnji",
            ".shi nji",
        ],
    )
    def test_installs_even_with_broken_characters_in_it(self, tmp_path: Path, name: str) -> None:
        state = tmp_path / name
        install_settings.install(state, home=tmp_path)
        deny = load_settings_file(state / "engine" / common)["permissions"]["deny"]
        assert f"Read(~/{name}/credentials.json)" in deny

    def test_relative_path_is_recorded_as_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        install_settings.install(Path(".shinji"), home=tmp_path)
        deny = load_settings_file(tmp_path / ".shinji" / "engine" / common)["permissions"]["deny"]
        assert "Read(~/.shinji/credentials.json)" in deny


class TestMismatchCheck:
    """install() skips existing files, so fixing the template never reaches a running bot;
    check() must report that drift."""

    def test_a_freshly_laid_state_has_no_drift(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        assert install_settings.check(state, home=tmp_path) == []

    def test_missing_overlay_file_is_reported(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        (state / "engine" / trust).unlink()
        result = install_settings.check(state, home=tmp_path)
        assert len(result) == 1 and trust in result[0] and "파일 없음" in result[0]

    def test_reports_if_item_removed_from_sample_remains(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        common_copy = state / "engine" / common
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        document["permissions"]["deny"].append("Read(~/.claude/**)")
        common_copy.write_text(json.dumps(document), encoding="utf-8")
        result = install_settings.check(state, home=tmp_path)
        assert any("본보기에서 뺀 항목이 남음 Read(~/.claude/**)" in line_text for line_text in result)

    def test_reports_if_sample_item_missing(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        general_copy = state / "engine" / general
        general_copy.write_text(
            '{"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}', encoding="utf-8"
        )
        result = install_settings.check(state, home=tmp_path)
        assert result == [f"{general_copy} : 본보기에 있는데 없음 Read(~/.claude/**)"]

    def test_also_reports_removed_item_holding_state_path(self, tmp_path: Path) -> None:
        """If a RETIRED entry contains __STATE__, it must be converted to the deployed notation before comparing;
        otherwise a leftover Read(~/.shinji/engine/**) in the deployed file is missed.
        """
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        common_copy = state / "engine" / common
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        document["permissions"]["deny"].append("Read(~/.shinji/engine/**)")
        common_copy.write_text(json.dumps(document), encoding="utf-8")
        result = install_settings.check(state, home=tmp_path)
        assert any("뺀 항목이 남음 Read(~/.shinji/engine/**)" in line_text for line_text in result)

    def test_items_added_by_the_organization_and_broader_items_are_not_reported(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        common_copy = state / "engine" / common
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        deny = document["permissions"]["deny"]
        narrow_item = [item for item in deny if item.startswith("Read(~/.config/")]
        document["permissions"]["deny"] = [item for item in deny if item not in narrow_item]
        document["permissions"]["deny"] += ["Read(~/.config/**)", "Read(//srv/company/**)"]
        common_copy.write_text(json.dumps(document), encoding="utf-8")
        assert install_settings.check(state, home=tmp_path) == []


class TestEngineDirectoryReading:
    def test_sample_does_not_block_engine_reading_wholesale(self) -> None:
        deny = load_settings_file(_ASSET_DIR / common)["permissions"]["deny"]
        assert "Read(__STATE__/engine/**)" not in deny
        assert "Read(__STATE__/engine/*env*)" in deny
        assert "Read(__STATE__/engine/gemini-home/**)" in deny

    def test_engine_writes_are_blocked_as_is(self) -> None:
        deny = load_settings_file(_ASSET_DIR / common)["permissions"]["deny"]
        assert "Write(__STATE__/engine/**)" in deny
        assert "Edit(__STATE__/engine/**)" in deny


class TestOpsArtifactMatch:
    """install() skips existing files, so a template edit does not reach running bots; sync() closes that gap."""

    def _old_production_files(self, tmp_path: Path) -> tuple[Path, Path]:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        common_copy = state / "engine" / common
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        deny = [item for item in document["permissions"]["deny"] if "engine/*env*" not in item]
        deny = [item for item in deny if "engine/gemini-home" not in item]
        document["permissions"]["deny"] = ["Read(~/.shinji/engine/**)", *deny]
        common_copy.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return state, common_copy

    def test_deletes_removed_items_and_adds_missing_items(self, tmp_path: Path) -> None:
        state, common_copy = self._old_production_files(tmp_path)
        fixed_item = install_settings.sync(state, home=tmp_path)
        deny = load_settings_file(common_copy)["permissions"]["deny"]
        assert "Read(~/.shinji/engine/**)" not in deny
        assert "Read(~/.shinji/engine/*env*)" in deny
        assert "Read(~/.shinji/engine/gemini-home/**)" in deny
        assert "Write(~/.shinji/engine/**)" in deny
        assert (
            any("뺐다" in line_text for line_text in fixed_item)
            and any("더했다" in line_text for line_text in fixed_item)
        )
        assert install_settings.check(state, home=tmp_path) == []

    def test_leaves_file_before_fixing(self, tmp_path: Path) -> None:
        state, common_copy = self._old_production_files(tmp_path)
        install_settings.sync(state, home=tmp_path)
        backup = common_copy.with_name(common_copy.name + ".bak-sync")
        assert "Read(~/.shinji/engine/**)" in json.loads(backup.read_text(encoding="utf-8"))["permissions"]["deny"]

    def test_a_matching_production_file_is_not_touched(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        before = (state / "engine" / common).read_text(encoding="utf-8")
        assert install_settings.sync(state, home=tmp_path) == []
        assert (state / "engine" / common).read_text(encoding="utf-8") == before
        assert not (state / "engine" / (common + ".bak-sync")).exists()

    def test_items_added_by_the_organization_are_kept(self, tmp_path: Path) -> None:
        state, common_copy = self._old_production_files(tmp_path)
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        document["permissions"]["deny"].append("Read(//srv/company/**)")
        common_copy.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        install_settings.sync(state, home=tmp_path)
        assert "Read(//srv/company/**)" in load_settings_file(common_copy)["permissions"]["deny"]


class TestConfigDirectoryDenyRemains:
    """The profile self-edit command reads ~/.config on the bot's behalf, so the engine must keep refusing
    the agent's own reads there (cat, python open and the Read tool all hit these rules)."""

    _NARROW = ("Read(~/.config/gcloud/**)", "Read(~/.config/gh/**)", "Read(~/.config/op/**)")

    def test_template_keeps_the_config_directory_denies(self) -> None:
        deny = load_settings_file(_ASSET_DIR / common)["permissions"]["deny"]
        assert set(self._NARROW) <= set(deny)

    @pytest.mark.parametrize("name", [common, general, owner, trust, operator_full_access])
    def test_no_template_allows_the_profile_directory(self, name: str) -> None:
        permission = load_settings_file(_ASSET_DIR / name).get("permissions") or {}
        assert not [item for item in permission.get("allow") or [] if ".config" in item]

    def test_sync_keeps_a_broad_config_deny_the_operator_added(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        common_copy = state / "engine" / common
        document = json.loads(common_copy.read_text(encoding="utf-8"))
        document["permissions"]["deny"].append("Read(~/.config/**)")
        common_copy.write_text(json.dumps(document), encoding="utf-8")
        install_settings.sync(state, home=tmp_path)
        assert "Read(~/.config/**)" in load_settings_file(common_copy)["permissions"]["deny"]

    def test_owner_turn_merge_still_denies_the_config_directory(self, tmp_path: Path) -> None:
        state = tmp_path / ".shinji"
        install_settings.install(state, home=tmp_path)
        merged_item = merge_settings(
            load_settings_file(state / "engine" / common), load_settings_file(state / "engine" / owner),
        )
        assert set(self._NARROW) <= set(merged_item["permissions"]["deny"])
