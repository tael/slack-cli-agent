from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]


def _tool() -> Any:
    spec = importlib.util.spec_from_file_location("slack_app_tool", REPO / "tools" / "slack-app.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _canonical(tmp_path: Path) -> Path:
    path = tmp_path / "bot.json"
    path.write_text(
        json.dumps({
            "display_information": {"name": "예시봇"},
            "features": {"app_home": {"messages_tab_enabled": True}},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> Any:
    module = _tool()
    # Token rotation touches the network and disk; this test only covers the export result reaching the diff.
    monkeypatch.setattr(module, "rotate", lambda ws: "토큰")
    return module


def _export_target(tool: Any, monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]) -> list[str]:
    invoking_method: list[str] = []

    def fake_post(method: str, data: dict[str, str], token: str | None = None) -> dict[str, Any]:
        invoking_method.append(method)
        return response

    monkeypatch.setattr(tool, "_post", fake_post)
    return invoking_method


class TestDiffCommand:
    def test_equal_gives_exit_code_0(
        self, tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        canonical = _canonical(tmp_path)
        remote = json.loads(canonical.read_text(encoding="utf-8"))
        remote["settings"] = {"org_deploy_enabled": False}
        method_used = _export_target(tool, monkeypatch, {"ok": True, "manifest": remote})

        with pytest.raises(SystemExit) as exc:
            tool.main(["slack-app.py", "diff", "ws", "A123", str(canonical)])

        assert exc.value.code == 0
        assert method_used == ["apps.manifest.export"]
        assert "정본과 같다" in capsys.readouterr().out

    def test_if_different_gives_exit_code_1_and_the_difference(
        self, tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        canonical = _canonical(tmp_path)
        _export_target(tool, monkeypatch, {
            "ok": True,
            "manifest": {"display_information": {"name": "예시봇"}, "features": {}},
        })

        with pytest.raises(SystemExit) as exc:
            tool.main(["slack-app.py", "diff", "ws", "A123", str(canonical)])

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "features.app_home" in out
        assert "차이 1건" in out

    def test_export_failure_stops_with_reason(
        self, tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reading a failure as 'no diff' would make the command pass while checking nothing."""
        _export_target(tool, monkeypatch, {"ok": False, "error": "app_not_found"})

        with pytest.raises(SystemExit) as exc:
            tool.main(["slack-app.py", "diff", "ws", "A123", str(_canonical(tmp_path))])

        assert exc.value.code != 0
        assert "app_not_found" in str(exc.value)

    def test_exports_with_the_app_id_that_was_passed(
        self, tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Swapping the arguments would still pass the tests above."""
        received: dict[str, str] = {}

        def fake_post(method: str, data: dict[str, str], token: str | None = None) -> dict[str, Any]:
            received.update(data)
            return {"ok": True, "manifest": json.loads(_canonical(tmp_path).read_text(encoding="utf-8"))}

        monkeypatch.setattr(tool, "_post", fake_post)
        with pytest.raises(SystemExit):
            tool.main(["slack-app.py", "diff", "ws", "A999", str(_canonical(tmp_path))])

        assert received["app_id"] == "A999"
