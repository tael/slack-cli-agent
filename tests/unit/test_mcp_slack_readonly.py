"""Slack read-only MCP server: restores attachments/blocks/files/link previews/thread_broadcast
beyond text, and falls back to the user token in channels the bot has not joined.

No network is used; call and transcript are both faked.
"""

from __future__ import annotations

import urllib.request
from pathlib import Path

import pytest

from slack_cli_agent.mcp.slack_readonly import (
    TOOLS,
    LookupResult,
    handle_lookup,
    lookup_message,
    reconstruct_message,
)
from slack_cli_agent.slack.attachments import (
    attachment_body_texts,
    file_metadata,
    is_unfurl_attachment,
    unfurl_matches,
    unfurled_messages,
)
from slack_cli_agent.slack.credentials import USER_TOKEN_ENV, CredentialResolver
from slack_cli_agent.slack.linked_threads import LinkedThread, LinkedThreadReader
from slack_cli_agent.slack.permalinks import SlackLink
from slack_cli_agent.slack.transcript import TranscriptRead

GRAFANA_ATTACHMENTS = [
    {
        "pretext": "DatasourceError 8건",
        "title": "모니터링-부릉-내부 알림",
        "text": "datasource 연결이 끊겼습니다.",
        "fields": [{"title": "severity", "value": "critical"}],
        "fallback": "폴백 본문",
    }
]

UNFURL_ATTACHMENTS = [
    {
        "is_msg_unfurl": True,
        "from_url": "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049",
        "author_name": "홍길동",
        "ts": "1788253544.408049",
        "text": "허지우님 요청 본문 전체",
    }
]


class TestAttachmentBodyPureFunction:
    """Reconstruction helpers added to attachments.py. They must follow the same criteria
    as examplebot fmt()/blocks_text (expanded previews vs alert-style attachments)."""

    def test_only_unfurl_attachment_is_taken_as_link_preview(self) -> None:
        assert is_unfurl_attachment(UNFURL_ATTACHMENTS[0]) is True
        assert is_unfurl_attachment(GRAFANA_ATTACHMENTS[0]) is False

    def test_restores_body_from_alert_like_attachment(self) -> None:
        texts = attachment_body_texts(GRAFANA_ATTACHMENTS)
        assert len(texts) == 1
        assert "datasource 연결이 끊겼습니다." in texts[0]
        assert "DatasourceError 8건" in texts[0]
        assert "severity: critical" in texts[0]

    def test_unfurl_attachment_is_excluded_from_alert_like_body(self) -> None:
        assert attachment_body_texts(UNFURL_ATTACHMENTS) == ()

    def test_returns_empty_tuple_without_body_or_fallback(self) -> None:
        assert attachment_body_texts([{"color": "#ff0000"}]) == ()

    def test_the_link_preview_body_is_revived(self) -> None:
        out = unfurled_messages(UNFURL_ATTACHMENTS)
        assert out == (
            {
                "author": "홍길동",
                "ts": "1788253544.408049",
                "from_url": "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049",
                "text": "허지우님 요청 본문 전체",
            },
        )

    def test_alert_like_attachment_is_excluded_from_unfurl_body(self) -> None:
        assert unfurled_messages(GRAFANA_ATTACHMENTS) == ()

    def test_no_attachment_gives_empty_tuple_for_both(self) -> None:
        assert attachment_body_texts(None) == ()
        assert unfurled_messages(None) == ()
        assert unfurled_messages([]) == ()

    def test_selects_only_file_metadata(self) -> None:
        files = [
            {"id": "F1", "name": "식단표.png", "mimetype": "image/png", "url_private": "내부용"},
        ]
        assert file_metadata(files) == ({"id": "F1", "name": "식단표.png", "mimetype": "image/png"},)
        assert file_metadata(None) == ()

    def test_checks_whether_unfurl_attachment_belongs_to_that_link(self) -> None:
        link = SlackLink(channel="C0EXAMPLE01", ts="1788253544.408049", thread_ts="1788253544.408049")
        assert unfurl_matches(UNFURL_ATTACHMENTS[0], link.channel, link.thread_ts) is True

    def test_unfurl_of_another_channel_drops_out_of_the_cross_check(self) -> None:
        assert unfurl_matches(UNFURL_ATTACHMENTS[0], "C0EXAMPLE90", "1788253544.408049") is False

    def test_alert_like_attachment_is_not_an_unfurl_comparison_target_to_begin_with(self) -> None:
        assert unfurl_matches(GRAFANA_ATTACHMENTS[0], "C0EXAMPLE01", "1788253544.408049") is False


class TestMessageReconstruction:

    def test_restores_empty_text_notification_from_attachments(self) -> None:
        msg = {"ts": "1799999999.000001", "text": "", "attachments": GRAFANA_ATTACHMENTS}
        out = reconstruct_message(msg)
        assert out["text"] == ""
        assert len(out["attachments_text"]) == 1
        assert "datasource 연결이 끊겼습니다." in out["attachments_text"][0]
        assert "unfurled_messages" not in out

    def test_a_link_share_message_carries_the_unfurled_body(self) -> None:
        msg = {"ts": "1788253599.000001", "text": "<링크>", "attachments": UNFURL_ATTACHMENTS}
        out = reconstruct_message(msg)
        assert out["unfurled_messages"] == (
            {
                "author": "홍길동",
                "ts": "1788253544.408049",
                "from_url": "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049",
                "text": "허지우님 요청 본문 전체",
            },
        )

    def test_file_only_message_emits_files(self) -> None:
        msg = {
            "ts": "1788253599.000002", "text": "",
            "files": [{"id": "F1", "name": "식단표.png", "mimetype": "image/png"}],
        }
        out = reconstruct_message(msg)
        assert out["files"] == [{"id": "F1", "name": "식단표.png", "mimetype": "image/png"}]

    def test_thread_broadcast_emits_the_parent_ts_together(self) -> None:
        msg = {
            "ts": "1788253600.000001", "text": "채널에도 보냄",
            "thread_ts": "1788253544.408049", "subtype": "thread_broadcast",
        }
        out = reconstruct_message(msg)
        assert out["thread_ts"] == "1788253544.408049"
        assert out["subtype"] == "thread_broadcast"

    def test_thread_parent_itself_does_not_emit_thread_ts(self) -> None:
        msg = {"ts": "1788253544.408049", "text": "부모글", "thread_ts": "1788253544.408049"}
        out = reconstruct_message(msg)
        assert "thread_ts" not in out

    def test_with_text_blocks_text_is_not_emitted(self) -> None:
        msg = {"ts": "1", "text": "이미 본문 있음", "blocks": [{"type": "header", "text": {"text": "제목"}}]}
        out = reconstruct_message(msg)
        assert "blocks_text" not in out

    def test_empty_text_is_revived_from_blocks(self) -> None:
        msg = {
            "ts": "1", "text": "",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "블록 본문"}}],
        }
        out = reconstruct_message(msg)
        assert out["blocks_text"] == "블록 본문"


def _by_method(responses: dict[tuple[str, str], dict]):
    calls: list[tuple[str, str]] = []

    def _fn(method: str, params: dict, token: str) -> dict:
        calls.append((method, token))
        return responses.get((method, token), {"ok": False, "error": "unexpected_call"})

    return _fn, calls


class TestPrivateChannelUserSessionBoundary:
    """Private channels the bot is not invited to are read with the user session on owner
    turns only. Opening them on a non-owner turn would put conversations only the owner
    can see into that person's answer. Personal conversations (DM, group DM) are never
    opened on any turn."""

    def _responses(self, channel: dict) -> dict[tuple[str, str], dict]:
        return {
            ("conversations.replies", "봇토큰"): {"ok": False, "error": "channel_not_found"},
            ("conversations.info", "사용자토큰"): {"ok": True, "channel": channel},
            ("conversations.replies", "사용자토큰"): {"ok": True, "messages": [{"ts": "1.1", "text": "비공개 본문"}]},
        }

    def test_non_owner_turn_does_not_read_private_channel_with_user_token(self) -> None:
        call, calls = _by_method(self._responses({"is_private": True}))
        result = lookup_message(call, "G1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert result.message is None
        assert ("conversations.replies", "사용자토큰") not in calls
        assert "소유자" in result.reason

    def test_owner_turn_reads_private_channel_with_user_token(self) -> None:
        call, calls = _by_method(self._responses({"is_private": True}))
        result = lookup_message(
            call, "G1", "1.1", bot_token="봇토큰", user_token="사용자토큰", owner_turn=True
        )
        assert calls[-1] == ("conversations.replies", "사용자토큰")
        assert result.ok is True
        assert result.used_user_token is True
        assert result.message == {"ts": "1.1", "text": "비공개 본문"}

    @pytest.mark.parametrize("flag", ["is_im", "is_mpim"])
    @pytest.mark.parametrize("owner_turn", [False, True])
    def test_private_conversation_is_never_read_on_any_turn(self, flag: str, owner_turn: bool) -> None:
        call, calls = _by_method(self._responses({flag: True, "is_private": True}))
        result = lookup_message(
            call, "D1", "1.1", bot_token="봇토큰", user_token="사용자토큰", owner_turn=owner_turn
        )
        assert result.ok is False
        assert ("conversations.replies", "사용자토큰") not in calls

    @pytest.mark.parametrize("owner_turn", [False, True])
    def test_unknown_channel_category_is_not_read_with_user_token(self, owner_turn: bool) -> None:
        responses = self._responses({})
        responses[("conversations.info", "사용자토큰")] = {"ok": False, "error": "channel_not_found"}
        call, calls = _by_method(responses)
        result = lookup_message(
            call, "G1", "1.1", bot_token="봇토큰", user_token="사용자토큰", owner_turn=owner_turn
        )
        assert result.ok is False
        assert ("conversations.replies", "사용자토큰") not in calls

    def test_tool_calls_follow_the_owner_turn_environment_variable(self) -> None:
        call, _ = _by_method(self._responses({"is_private": True}))
        args = {"channel": "G1", "ts": "1.1"}
        out = handle_lookup(args, call=call, bot_token="봇토큰", user_token="사용자토큰")
        assert "error" in out
        out = handle_lookup(
            args, call=call, bot_token="봇토큰", user_token="사용자토큰", owner_turn=True
        )
        assert out["text"] == "비공개 본문"

    def test_owner_turn_verdict_is_true_only_when_env_var_is_1(self) -> None:
        from slack_cli_agent.mcp.slack_readonly import OWNER_TURN_ENV, owner_turn_from

        assert owner_turn_from({OWNER_TURN_ENV: "1"}) is True
        assert owner_turn_from({}) is False
        assert owner_turn_from({OWNER_TURN_ENV: "0"}) is False
        assert owner_turn_from({OWNER_TURN_ENV: "true"}) is False

    def test_user_token_call_carries_d_cookie(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An xoxc session token fails with invalid_auth without the d cookie. Do not send it on bot-token calls."""
        import io
        import json as _json

        from slack_cli_agent.mcp import slack_readonly

        sent: list[dict[str, str]] = []

        def _urlopen(req, timeout):
            sent.append(dict(req.header_items()))
            return io.BytesIO(_json.dumps({"ok": True}).encode())

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
        call = slack_readonly._default_caller(user_token="xoxc-1", user_cookie="xoxd-2")
        call("conversations.info", {"channel": "G1"}, "xoxc-1")
        call("conversations.info", {"channel": "G1"}, "xoxb-1")
        assert sent[0].get("Cookie") == "d=xoxd-2"
        assert "Cookie" not in sent[1]


class TestLookupTokenSelection:
    """lookup_message(): if the bot token is blocked, use the user token; if there is
    none either, give up with a reason."""

    def _call(self, responses: dict[str, dict]):
        calls: list[tuple[str, str]] = []

        def _fn(method: str, params: dict, token: str) -> dict:
            calls.append((method, token))
            return responses[token]

        return _fn, calls

    def test_direct_search_with_bot_token_does_not_use_user_token(self) -> None:
        call, calls = self._call({
            "봇토큰": {"ok": True, "messages": [{"ts": "1.1", "text": "본문"}]},
        })
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result == LookupResult(ok=True, message={"ts": "1.1", "text": "본문"})
        assert calls == [("conversations.replies", "봇토큰")]

    def test_an_uninvited_public_channel_is_looked_up_again_with_the_user_token(self) -> None:
        call, calls = _by_method({
            ("conversations.replies", "봇토큰"): {"ok": False, "error": "not_in_channel"},
            ("conversations.info", "사용자토큰"): {"ok": True, "channel": {"is_private": False}},
            ("conversations.replies", "사용자토큰"): {"ok": True, "messages": [{"ts": "1.1", "text": "본문"}]},
        })
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is True
        assert result.used_user_token is True
        assert calls == [
            ("conversations.replies", "봇토큰"),
            ("conversations.info", "사용자토큰"),
            ("conversations.replies", "사용자토큰"),
        ]

    def test_backs_off_with_reason_if_user_token_not_configured(self) -> None:
        call, calls = self._call({"봇토큰": {"ok": False, "error": "not_in_channel"}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="")
        assert result.ok is False
        assert "not_in_channel" in result.reason
        assert "사용자 토큰" in result.reason
        assert calls == [("conversations.replies", "봇토큰")]

    def test_error_unrelated_to_channel_visibility_is_not_retried_with_user_token(self) -> None:
        call, calls = self._call({"봇토큰": {"ok": False, "error": "rate_limited"}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert "rate_limited" in result.reason
        assert calls == [("conversations.replies", "봇토큰")]

    def test_if_both_fail_the_reasons_of_both_are_left(self) -> None:
        call, _ = self._call({
            "봇토큰": {"ok": False, "error": "not_in_channel"},
            "사용자토큰": {"ok": False, "error": "invalid_auth"},
        })
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert "not_in_channel" in result.reason
        assert "invalid_auth" in result.reason

    def test_says_so_if_neither_bot_token_nor_user_token(self) -> None:
        call, calls = self._call({})
        result = lookup_message(call, "C1", "1.1", bot_token="", user_token="")
        assert result.ok is False
        assert calls == []

    def test_leaves_reason_when_message_for_that_ts_is_not_found(self) -> None:
        call, _ = self._call({"봇토큰": {"ok": True, "messages": [{"ts": "9.9", "text": "다른 글"}]}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰")
        assert result.ok is False
        assert "찾지 못했다" in result.reason

    def test_with_thread_ts_it_looks_up_with_the_parent_ts_as_anchor(self) -> None:
        seen = {}

        def _fn(method, params, token):
            seen.update(params)
            return {"ok": True, "messages": [{"ts": "1.2", "text": "답글"}]}

        result = lookup_message(_fn, "C1", "1.2", thread_ts="1.1", bot_token="봇토큰")
        assert result.ok is True
        assert seen["ts"] == "1.1"  # anchor on the thread parent for conversations.replies
        assert seen["latest"] == "1.2"  # pin the target message itself with latest/oldest
        assert seen["oldest"] == "1.2"


class TestToolHandler:
    def test_a_normal_lookup_returns_the_channel_and_reconstruction_result(self) -> None:
        def _call(method, params, token):
            return {"ok": True, "messages": [{"ts": "1.1", "text": "", "attachments": GRAFANA_ATTACHMENTS}]}

        out = handle_lookup({"channel": "C1", "ts": "1.1"}, call=_call, bot_token="봇", user_token="")
        assert out["channel"] == "C1"
        assert len(out["attachments_text"]) == 1

    def test_failure_emits_only_one_error_key(self) -> None:
        def _call(method, params, token):
            return {"ok": False, "error": "not_in_channel"}

        out = handle_lookup({"channel": "C1", "ts": "1.1"}, call=_call, bot_token="봇", user_token="")
        assert set(out) == {"error"}
        assert "not_in_channel" in out["error"]

    def test_there_is_one_lookup_tool_in_the_tool_list(self) -> None:
        names = [t["name"] for t in TOOLS]
        assert "slack_message_lookup" in names
        tool = next(t for t in TOOLS if t["name"] == "slack_message_lookup")
        assert set(tool["inputSchema"]["required"]) == {"channel", "ts"}


class TestUserTokenCredentials:
    """user_token resolves with the same precedence as bot_token/app_token
    (argument > environment variable > file)."""

    def _resolver(self, tmp_path: Path, env: dict | None = None) -> CredentialResolver:
        return CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=None, env=env or {},
        )

    def test_reads_by_an_environment_variable(self, tmp_path: Path) -> None:
        resolver = self._resolver(tmp_path, env={USER_TOKEN_ENV: "오너토큰"})
        assert resolver.user_token() == "오너토큰"

    def test_also_reads_from_file(self, tmp_path: Path) -> None:
        import json

        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "봇", "user_token": "오너파일토큰"}), encoding="utf-8")
        path.chmod(0o600)
        assert self._resolver(tmp_path).user_token() == "오너파일토큰"

    def test_unset_config_gives_empty_string(self, tmp_path: Path) -> None:
        assert self._resolver(tmp_path).user_token() == ""

    def test_argument_comes_first(self, tmp_path: Path) -> None:
        resolver = self._resolver(tmp_path, env={USER_TOKEN_ENV: "환경값"})
        assert resolver.user_token(given="인자값") == "인자값"


class TestLinkedThreadAttachmentsFallback:
    """A link whose live lookup failed rebuilds the body from the unfurl attachments the
    event already carried (a link shared from a private channel the bot was not invited to)."""

    MSG_LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    class _failing_stub:
        def read_thread(self, channel: str, thread_ts: str, before_ts: object = None) -> TranscriptRead:
            return TranscriptRead(body="", read_ok=False)

    def _reader(self) -> LinkedThreadReader:
        return LinkedThreadReader(
            transcript=self._failing_stub(), channel_name=lambda c: "테스트", max_links=3,
        )

    def test_the_body_is_recovered_from_attachments_even_if_the_lookup_fails(self) -> None:
        reader = self._reader()
        out = reader.of(self.MSG_LINK, self_channel="C099", attachments=UNFURL_ATTACHMENTS)
        assert out == (LinkedThread(name="테스트", body="허지우님 요청 본문 전체", read_ok=True),)

    def test_without_a_matching_attachment_it_is_still_a_read_failure(self) -> None:
        reader = self._reader()
        other_channel_attachment = [{**UNFURL_ATTACHMENTS[0], "from_url": "https://example.slack.com/archives/C0EXAMPLE90/p1788253544408049"}]
        out = reader.of(self.MSG_LINK, self_channel="C099", attachments=other_channel_attachment)
        assert out == (LinkedThread(name="테스트", body="", read_ok=False),)

    def test_without_attachments_same_as_existing(self) -> None:
        reader = self._reader()
        assert reader.of(self.MSG_LINK, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))
