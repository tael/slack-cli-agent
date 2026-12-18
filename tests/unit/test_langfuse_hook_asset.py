"""The Langfuse hook the bot code depends on is a bundled asset that install-settings lays and checks."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_HOOK_ASSET = _REPO / "src" / "slack_cli_agent" / "assets" / "engine" / "hooks" / "langfuse_hook.py.asset"

_SPEC = importlib.util.spec_from_file_location("install_settings", _REPO / "tools" / "install-settings.py")
assert _SPEC and _SPEC.loader
install_settings = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(install_settings)


def _installed(tmp_path: Path) -> tuple[Path, Path]:
    state = tmp_path / ".shinji"
    install_settings.install(state, home=tmp_path)
    return state, state / "engine" / "hooks" / "langfuse_hook.py"


class TestBundledHook:
    def test_the_asset_carries_what_the_bot_code_relies_on(self) -> None:
        text = _HOOK_ASSET.read_text(encoding="utf-8")
        for needle in ("SCA_REQUEST_RECEIVED_AT", "SCA_LANGFUSE_TRACE_ID", "bot_trace_claims"):
            assert needle in text

    def test_the_asset_ships_in_the_package(self) -> None:
        data = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))
        assert "engine/hooks/*.asset" in data["tool"]["setuptools"]["package-data"]["slack_cli_agent.assets"]

    def test_the_notice_names_the_plugin_and_keeps_its_license(self) -> None:
        text = (_HOOK_ASSET.parent / "langfuse_hook.NOTICE").read_text(encoding="utf-8")
        assert "MIT License" in text and "Langfuse GmbH" in text and "1.2.2" in text


class TestHookInstall:
    def test_plain_install_does_not_lay_the_hook(self, tmp_path: Path) -> None:
        _, hook = _installed(tmp_path)
        assert not hook.exists()

    def test_install_hook_lays_a_byte_identical_copy(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        assert install_settings.install_hook(state) == [hook]
        assert hook.read_bytes() == _HOOK_ASSET.read_bytes()

    def test_install_hook_keeps_an_existing_file(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        hook.parent.mkdir(parents=True)
        hook.write_text("old\n", encoding="utf-8")
        assert install_settings.install_hook(state) == []
        assert hook.read_text(encoding="utf-8") == "old\n"


class TestHookCheck:
    def test_a_bot_without_the_hook_is_not_reported(self, tmp_path: Path) -> None:
        state, _ = _installed(tmp_path)
        assert install_settings.check(state, home=tmp_path) == []

    def test_a_matching_hook_has_no_drift(self, tmp_path: Path) -> None:
        state, _ = _installed(tmp_path)
        install_settings.install_hook(state)
        assert install_settings.check(state, home=tmp_path) == []

    def test_a_different_hook_is_reported_with_the_line_difference(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        install_settings.install_hook(state)
        hook.write_text(hook.read_text(encoding="utf-8") + "extra = 1\n", encoding="utf-8")
        result = install_settings.check(state, home=tmp_path)
        assert len(result) == 1 and str(hook) in result[0] and "훅이 본보기와 다름" in result[0]

    def test_an_older_hook_is_reported(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        hook.parent.mkdir(parents=True)
        hook.write_text("\n".join(_HOOK_ASSET.read_text(encoding="utf-8").splitlines()[:100]) + "\n", encoding="utf-8")
        assert any("훅이 본보기와 다름" in line for line in install_settings.check(state, home=tmp_path))


class TestHookSync:
    def test_sync_leaves_the_hook_alone(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        hook.parent.mkdir(parents=True)
        hook.write_text("old\n", encoding="utf-8")
        install_settings.sync(state, home=tmp_path)
        assert hook.read_text(encoding="utf-8") == "old\n"

    def test_sync_hook_overwrites_after_backing_up(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        hook.parent.mkdir(parents=True)
        hook.write_text("old\n", encoding="utf-8")
        assert len(install_settings.sync_hook(state)) == 1
        assert hook.read_bytes() == _HOOK_ASSET.read_bytes()
        assert hook.with_name(hook.name + ".bak-sync").read_text(encoding="utf-8") == "old\n"
        assert install_settings.check(state, home=tmp_path) == []

    def test_a_second_sync_hook_keeps_the_first_backup(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        hook.parent.mkdir(parents=True)
        hook.write_text("first\n", encoding="utf-8")
        install_settings.sync_hook(state)
        hook.write_text("second\n", encoding="utf-8")
        install_settings.sync_hook(state)
        assert hook.with_name(hook.name + ".bak-sync").read_text(encoding="utf-8") == "first\n"
        assert hook.with_name(hook.name + ".bak-sync.2").read_text(encoding="utf-8") == "second\n"

    def test_sync_hook_does_nothing_when_the_hook_is_absent_or_equal(self, tmp_path: Path) -> None:
        state, hook = _installed(tmp_path)
        assert install_settings.sync_hook(state) == []
        assert not hook.exists()
        install_settings.install_hook(state)
        assert install_settings.sync_hook(state) == []
