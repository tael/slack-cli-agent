from __future__ import annotations

import importlib.util
from pathlib import Path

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
