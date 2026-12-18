from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from slack_cli_agent.slack.app_registry import AppEntry, AppRegistry

_SPEC = importlib.util.spec_from_file_location(
    "slack_app_tool", Path(__file__).resolve().parents[2] / "tools" / "slack-app.py"
)
assert _SPEC and _SPEC.loader
slack_app = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(slack_app)


class TestMultipartBody:
    def test_carries_the_field_and_file(self, tmp_path: Path) -> None:
        png = tmp_path / "icon.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + "바이트".encode())

        body, content_type = slack_app.multipart_body({"app_id": "A1"}, "file", png)

        assert content_type.startswith("multipart/form-data; boundary=")
        boundary = content_type.split("boundary=")[1]
        assert boundary.encode() in body
        assert b'name="app_id"' in body
        assert b"A1" in body
        assert b'name="file"; filename="icon.png"' in body
        assert b"\x89PNG" in body

    def test_body_ends_at_last_boundary(self, tmp_path: Path) -> None:
        png = tmp_path / "icon.png"
        png.write_bytes(b"x")

        body, content_type = slack_app.multipart_body({}, "file", png)
        boundary = content_type.split("boundary=")[1]

        assert body.endswith(f"--{boundary}--\r\n".encode())

    def test_the_line_break_is_crlf(self, tmp_path: Path) -> None:
        png = tmp_path / "icon.png"
        png.write_bytes(b"x")

        body, _ = slack_app.multipart_body({"app_id": "A1"}, "file", png)

        assert b'name="app_id"\r\n\r\nA1\r\n' in body


class TestBotNameRecovery:

    def test_bot_user_is_chosen_by_app_id(self) -> None:
        members = [
            {"id": "U1", "is_bot": True, "profile": {"api_app_id": "A_OTHER"}},
            {"id": "U2", "is_bot": False, "profile": {"api_app_id": "A1"}},
            {"id": "U3", "is_bot": True, "deleted": True, "profile": {"api_app_id": "A1"}},
            {"id": "U4", "is_bot": True, "profile": {"api_app_id": "A1"}},
        ]
        assert slack_app.bot_user_of(members, "A1")["id"] == "U4"
        assert slack_app.bot_user_of(members, "A9") is None

    def test_overwritten_with_english_is_a_recovery_target(self) -> None:
        covered = {"profile": {"real_name": "guchipachi", "display_name": ""}}
        normal = {"profile": {"real_name": "구치파치", "display_name": "구치파치"}}
        assert slack_app.needs_name_restore(covered, "구치파치")
        assert not slack_app.needs_name_restore(normal, "구치파치")


class TestMissingManifest:
    def _registry(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppRegistry:
        registry = AppRegistry(tmp_path / "registry.json")
        monkeypatch.setattr(slack_app, "AppRegistry", lambda: registry)
        return registry

    def test_register_refuses_a_missing_manifest(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        registry = self._registry(monkeypatch, tmp_path)
        missing = tmp_path / "nakchal.json"

        with pytest.raises(SystemExit) as exc:
            slack_app.main(["slack-app.py", "register", "ws", "A1", "nakchal", str(missing)])

        assert "정본 파일 없음" in str(exc.value)
        assert str(missing.resolve()) in str(exc.value)
        assert registry.get("nakchal") is None

    def test_register_writes_when_the_manifest_exists(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        registry = self._registry(monkeypatch, tmp_path)
        manifest = tmp_path / "nakchal.json"
        manifest.write_text("{}", encoding="utf-8")

        slack_app.main(["slack-app.py", "register", "ws", "A1", "nakchal", str(manifest)])

        assert registry.get("nakchal") is not None

    def test_discover_refuses_a_missing_manifest(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        registry = self._registry(monkeypatch, tmp_path)
        monkeypatch.setattr(slack_app, "_app_id_of", lambda name: "A1")

        with pytest.raises(SystemExit) as exc:
            slack_app.main(["slack-app.py", "discover", "ws", "nakchal", str(tmp_path / "x.json")])

        assert "정본 파일 없음" in str(exc.value)
        assert registry.get("nakchal") is None

    def test_audit_names_the_missing_file_and_counts_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        registry = self._registry(monkeypatch, tmp_path)
        missing = tmp_path / "nakchal.json"
        registry.register(AppEntry("nakchal", "ws", "A1", missing))

        with pytest.raises(SystemExit) as exc:
            slack_app.main(["slack-app.py", "audit"])

        out = capsys.readouterr().out
        assert exc.value.code == 1
        assert f"nakchal: 정본 파일 없음: {missing}" in out
        assert "조회 실패" not in out
        assert "이상 1건" in out


class TestSaveManifest:
    GOOD = (
        '{"display_information": {"name": "n"}, "features": {}, '
        '"oauth_config": {}, "settings": {}}'
    )

    def test_export_is_saved_as_canonical(self, tmp_path: Path) -> None:
        dest = tmp_path / "slack-apps" / "bot.json"

        note = slack_app.save_manifest("ws", "A1", dest, fetch=lambda ws, app: self.GOOD)

        assert dest.read_text(encoding="utf-8") == self.GOOD
        assert "경고" not in note

    def test_failed_export_falls_back_with_a_warning(self, tmp_path: Path) -> None:
        fallback = tmp_path / "fb.json"
        fallback.write_text(self.GOOD, encoding="utf-8")
        dest = tmp_path / "bot.json"

        def boom(ws: str, app: str) -> str:
            raise RuntimeError("ratelimited")

        note = slack_app.save_manifest("ws", "A1", dest, fallback, fetch=boom)

        assert dest.read_text(encoding="utf-8") == self.GOOD
        assert "경고" in note and "폴백" in note

    def test_secret_pattern_is_refused_and_nothing_is_written(self, tmp_path: Path) -> None:
        dest = tmp_path / "bot.json"
        leaked = self.GOOD.replace('"n"', '"xoxb-123"')

        with pytest.raises(SystemExit) as exc:
            slack_app.save_manifest("ws", "A1", dest, fetch=lambda ws, app: leaked)

        assert "비밀값" in str(exc.value)
        assert not dest.exists()

    def test_missing_top_level_key_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            slack_app.save_manifest("ws", "A1", tmp_path / "b.json", fetch=lambda w, a: '{"features": {}}')

    def test_existing_file_is_not_overwritten(self, tmp_path: Path) -> None:
        dest = tmp_path / "bot.json"
        dest.write_text("keep", encoding="utf-8")

        note = slack_app.save_manifest("ws", "A1", dest, fetch=lambda ws, app: self.GOOD)

        assert dest.read_text(encoding="utf-8") == "keep"
        assert "경고" in note

    def test_new_bot_script_saves_before_register(self) -> None:
        script = (Path(__file__).resolve().parents[2] / "tools" / "new-bot.sh").read_text(encoding="utf-8")

        assert script.index("save-manifest") < script.index(' register "$BOT_WORKSPACE"')


class TestAccessToken:
    NOW = 1_000_000.0

    def _setup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, age_hours: float | None) -> list[dict]:
        monkeypatch.setattr(slack_app, "BASE", tmp_path)
        (tmp_path / "t.refresh").write_text("xoxe-1-old")
        if age_hours is not None:
            access = tmp_path / "t.access"
            access.write_text("xoxe.xoxp-cached")
            stamp = self.NOW - age_hours * 3600
            os.utime(access, (stamp, stamp))
        calls: list[dict] = []

        def fake_post(method: str, data: dict[str, str], token: str | None = None) -> dict:
            calls.append({"method": method, **data})
            return {"ok": True, "token": "xoxe.xoxp-new", "refresh_token": "xoxe-1-new"}

        monkeypatch.setattr(slack_app, "_post", fake_post)
        return calls

    def test_fresh_access_is_reused_without_rotating(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = self._setup(monkeypatch, tmp_path, age_hours=10.9)

        assert slack_app.access_token("t", now=lambda: self.NOW) == "xoxe.xoxp-cached"
        assert calls == []
        assert (tmp_path / "t.refresh").read_text() == "xoxe-1-old"
        assert capsys.readouterr().err == ""

    def test_stale_access_rotates_and_warns_about_orca(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = self._setup(monkeypatch, tmp_path, age_hours=11.1)

        assert slack_app.access_token("t", now=lambda: self.NOW) == "xoxe.xoxp-new"
        assert [c["method"] for c in calls] == ["tooling.tokens.rotate"]
        assert (tmp_path / "t.refresh").read_text() == "xoxe-1-new"
        assert (tmp_path / "t.access").read_text() == "xoxe.xoxp-new"
        assert "Orca Slack 재연결 필요" in capsys.readouterr().err

    def test_missing_access_rotates(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls = self._setup(monkeypatch, tmp_path, age_hours=None)

        assert slack_app.access_token("t", now=lambda: self.NOW) == "xoxe.xoxp-new"
        assert len(calls) == 1

    def test_future_mtime_is_not_trusted(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls = self._setup(monkeypatch, tmp_path, age_hours=-1)

        assert slack_app.access_token("t", now=lambda: self.NOW) == "xoxe.xoxp-new"
        assert len(calls) == 1

    def test_invalid_refresh_token_explains_orca_conflict(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._setup(monkeypatch, tmp_path, age_hours=None)
        monkeypatch.setattr(slack_app, "_post", lambda *a, **k: {"ok": False, "error": "invalid_refresh_token"})

        with pytest.raises(SystemExit) as raised:
            slack_app.rotate("t")

        assert "Orca 가 토큰을 갱신해 로컬 refresh 가 무효" in str(raised.value)
        assert "t.refresh" in str(raised.value)
        assert (tmp_path / "t.refresh").read_text() == "xoxe-1-old"
