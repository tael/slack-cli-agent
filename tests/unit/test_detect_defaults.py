"""tools/detect-defaults.py: infer values for a new bot from the environment.

Workspace, owner and troubleshoot channel are organisation-specific, so the script must not carry defaults. It finds
candidates in the running environment and shows them to a person, who passes the chosen values on the command.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "detect_defaults", Path(__file__).resolve().parents[2] / "tools" / "detect-defaults.py"
)
assert _SPEC and _SPEC.loader
detect_defaults = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(detect_defaults)


def write_profile(base: Path, name: str, owner: str, channel: str) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{name}.json").write_text(
        json.dumps(
            {
                "name": name,
                "display_name": name,
                "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
                "owner_user_id": owner,
                "troubleshoot_channel": channel,
                "state_dir": str(base / name),
            }
        ),
        encoding="utf-8",
    )


class TestWorkspace:
    def test_finds_workspace_with_config_token(self, tmp_path: Path) -> None:
        cfg = tmp_path / "slack-app-config"
        cfg.mkdir()
        (cfg / "example.access").write_text("x", encoding="utf-8")
        (cfg / "example.refresh").write_text("x", encoding="utf-8")
        (cfg / "other.access").write_text("x", encoding="utf-8")

        assert detect_defaults.workspaces(cfg) == ["example", "other"]

    def test_a_missing_directory_gives_an_empty_list(self, tmp_path: Path) -> None:
        assert detect_defaults.workspaces(tmp_path / "없음") == []


class TestOwnerAndChannel:
    def test_collects_values_from_existing_bot(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, "asuka", "U1", "C1")
        write_profile(profiles, "rei", "U1", "C2")

        found = detect_defaults.from_profiles(profiles)

        assert found["owner_user_id"] == {"U1": ["asuka", "rei"]}
        assert found["troubleshoot_channel"] == {"C1": ["asuka"], "C2": ["rei"]}

    def test_sample_profile_is_not_counted(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, "asuka", "U1", "C1")
        (profiles / "example.example.json").write_text(
            json.dumps({"name": "example", "owner_user_id": "U0", "troubleshoot_channel": "C0"}),
            encoding="utf-8",
        )

        found = detect_defaults.from_profiles(profiles)

        assert "U0" not in found["owner_user_id"]

    def test_a_broken_profile_is_skipped(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, "asuka", "U1", "C1")
        (profiles / "broken.json").write_text("{ 깨짐", encoding="utf-8")

        found = detect_defaults.from_profiles(profiles)

        assert found["owner_user_id"] == {"U1": ["asuka"]}

    def test_blank_value_if_no_bot_at_all(self, tmp_path: Path) -> None:
        found = detect_defaults.from_profiles(tmp_path / "없음")
        assert found == {"owner_user_id": {}, "troubleshoot_channel": {}}
