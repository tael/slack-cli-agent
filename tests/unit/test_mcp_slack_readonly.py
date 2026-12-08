"""Slack read-only MCP server: restores attachments/blocks/files/link previews/thread_broadcast
beyond text, and falls back to the user token in channels the bot has not joined.

No network is used; call and transcript are both faked.
"""

from __future__ import annotations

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


class Test첨부본문_순수함수:
    """Reconstruction helpers added to attachments.py. They must follow the same criteria
    as mametchi fmt()/blocks_text (expanded previews vs alert-style attachments)."""

    def test_언퍼얼_첨부만_링크_미리보기로_잡는다(self) -> None:
        assert is_unfurl_attachment(UNFURL_ATTACHMENTS[0]) is True
        assert is_unfurl_attachment(GRAFANA_ATTACHMENTS[0]) is False

    def test_경보성_첨부에서_본문을_되살린다(self) -> None:
        texts = attachment_body_texts(GRAFANA_ATTACHMENTS)
        assert len(texts) == 1
        assert "datasource 연결이 끊겼습니다." in texts[0]
        assert "DatasourceError 8건" in texts[0]
        assert "severity: critical" in texts[0]

    def test_언퍼얼_첨부는_경보성_본문에서_제외한다(self) -> None:
        assert attachment_body_texts(UNFURL_ATTACHMENTS) == ()

    def test_본문도_fallback_도_없으면_빈_튜플이다(self) -> None:
        assert attachment_body_texts([{"color": "#ff0000"}]) == ()

    def test_링크_미리보기_본문을_되살린다(self) -> None:
        out = unfurled_messages(UNFURL_ATTACHMENTS)
        assert out == (
            {
                "author": "홍길동",
                "ts": "1788253544.408049",
                "from_url": "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049",
                "text": "허지우님 요청 본문 전체",
            },
        )

    def test_경보성_첨부는_언퍼얼_본문에서_제외한다(self) -> None:
        assert unfurled_messages(GRAFANA_ATTACHMENTS) == ()

    def test_첨부가_없으면_둘_다_빈_튜플이다(self) -> None:
        assert attachment_body_texts(None) == ()
        assert unfurled_messages(None) == ()
        assert unfurled_messages([]) == ()

    def test_파일_메타데이터만_추린다(self) -> None:
        files = [
            {"id": "F1", "name": "식단표.png", "mimetype": "image/png", "url_private": "내부용"},
        ]
        assert file_metadata(files) == ({"id": "F1", "name": "식단표.png", "mimetype": "image/png"},)
        assert file_metadata(None) == ()

    def test_언퍼얼_첨부가_그_링크의_것인지_대조한다(self) -> None:
        link = SlackLink(channel="C0EXAMPLE01", ts="1788253544.408049", thread_ts="1788253544.408049")
        assert unfurl_matches(UNFURL_ATTACHMENTS[0], link.channel, link.thread_ts) is True

    def test_다른_채널의_언퍼얼은_대조에서_떨어진다(self) -> None:
        assert unfurl_matches(UNFURL_ATTACHMENTS[0], "C0OTHER000", "1788253544.408049") is False

    def test_경보성_첨부는_애초에_언퍼얼_대조_대상이_아니다(self) -> None:
        assert unfurl_matches(GRAFANA_ATTACHMENTS[0], "C0EXAMPLE01", "1788253544.408049") is False


class Test메시지_재구성:

    def test_빈_text_알림을_attachments_로_복원한다(self) -> None:
        msg = {"ts": "1799999999.000001", "text": "", "attachments": GRAFANA_ATTACHMENTS}
        out = reconstruct_message(msg)
        assert out["text"] == ""
        assert len(out["attachments_text"]) == 1
        assert "datasource 연결이 끊겼습니다." in out["attachments_text"][0]
        assert "unfurled_messages" not in out

    def test_링크_공유_메시지는_언퍼얼_본문을_싣는다(self) -> None:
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

    def test_파일만_있는_메시지는_files_를_낸다(self) -> None:
        msg = {
            "ts": "1788253599.000002", "text": "",
            "files": [{"id": "F1", "name": "식단표.png", "mimetype": "image/png"}],
        }
        out = reconstruct_message(msg)
        assert out["files"] == [{"id": "F1", "name": "식단표.png", "mimetype": "image/png"}]

    def test_thread_broadcast_는_부모_ts_를_같이_낸다(self) -> None:
        msg = {
            "ts": "1788253600.000001", "text": "채널에도 보냄",
            "thread_ts": "1788253544.408049", "subtype": "thread_broadcast",
        }
        out = reconstruct_message(msg)
        assert out["thread_ts"] == "1788253544.408049"
        assert out["subtype"] == "thread_broadcast"

    def test_스레드_부모_자신은_thread_ts_를_안_낸다(self) -> None:
        msg = {"ts": "1788253544.408049", "text": "부모글", "thread_ts": "1788253544.408049"}
        out = reconstruct_message(msg)
        assert "thread_ts" not in out

    def test_text_가_있으면_blocks_text_를_안_낸다(self) -> None:
        msg = {"ts": "1", "text": "이미 본문 있음", "blocks": [{"type": "header", "text": {"text": "제목"}}]}
        out = reconstruct_message(msg)
        assert "blocks_text" not in out

    def test_text_가_비어_있으면_blocks_에서_되살린다(self) -> None:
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


class Test비공개_채널_사용자_세션_경계:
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

    def test_비소유자_턴은_비공개_채널을_사용자_토큰으로_읽지_않는다(self) -> None:
        call, calls = _by_method(self._responses({"is_private": True}))
        result = lookup_message(call, "G1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert result.message is None
        assert ("conversations.replies", "사용자토큰") not in calls
        assert "소유자" in result.reason

    def test_소유자_턴은_비공개_채널을_사용자_토큰으로_읽는다(self) -> None:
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
    def test_개인_대화는_어느_턴에서도_읽지_않는다(self, flag: str, owner_turn: bool) -> None:
        call, calls = _by_method(self._responses({flag: True, "is_private": True}))
        result = lookup_message(
            call, "D1", "1.1", bot_token="봇토큰", user_token="사용자토큰", owner_turn=owner_turn
        )
        assert result.ok is False
        assert ("conversations.replies", "사용자토큰") not in calls

    @pytest.mark.parametrize("owner_turn", [False, True])
    def test_채널_종류를_확인하지_못하면_사용자_토큰으로_읽지_않는다(self, owner_turn: bool) -> None:
        responses = self._responses({})
        responses[("conversations.info", "사용자토큰")] = {"ok": False, "error": "channel_not_found"}
        call, calls = _by_method(responses)
        result = lookup_message(
            call, "G1", "1.1", bot_token="봇토큰", user_token="사용자토큰", owner_turn=owner_turn
        )
        assert result.ok is False
        assert ("conversations.replies", "사용자토큰") not in calls

    def test_도구_호출은_소유자_턴_환경변수를_따른다(self) -> None:
        call, _ = _by_method(self._responses({"is_private": True}))
        args = {"channel": "G1", "ts": "1.1"}
        out = handle_lookup(args, call=call, bot_token="봇토큰", user_token="사용자토큰")
        assert "error" in out
        out = handle_lookup(
            args, call=call, bot_token="봇토큰", user_token="사용자토큰", owner_turn=True
        )
        assert out["text"] == "비공개 본문"

    def test_소유자_턴_판정은_환경변수가_1_일_때만_참이다(self) -> None:
        from slack_cli_agent.mcp.slack_readonly import OWNER_TURN_ENV, owner_turn_from

        assert owner_turn_from({OWNER_TURN_ENV: "1"}) is True
        assert owner_turn_from({}) is False
        assert owner_turn_from({OWNER_TURN_ENV: "0"}) is False
        assert owner_turn_from({OWNER_TURN_ENV: "true"}) is False

    def test_사용자_토큰_호출에는_d_쿠키를_싣는다(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An xoxc session token fails with invalid_auth without the d cookie. Do not send it on bot-token calls."""
        import io
        import json as _json

        from slack_cli_agent.mcp import slack_readonly

        sent: list[dict[str, str]] = []

        def _urlopen(req, timeout):
            sent.append(dict(req.header_items()))
            return io.BytesIO(_json.dumps({"ok": True}).encode())

        monkeypatch.setattr(slack_readonly.urllib.request, "urlopen", _urlopen)
        call = slack_readonly._default_caller(user_token="xoxc-1", user_cookie="xoxd-2")
        call("conversations.info", {"channel": "G1"}, "xoxc-1")
        call("conversations.info", {"channel": "G1"}, "xoxb-1")
        assert sent[0].get("Cookie") == "d=xoxd-2"
        assert "Cookie" not in sent[1]


class Test조회_토큰_선택:
    """lookup_message(): if the bot token is blocked, use the user token; if there is
    none either, give up with a reason."""

    def _call(self, responses: dict[str, dict]):
        calls: list[tuple[str, str]] = []

        def _fn(method: str, params: dict, token: str) -> dict:
            calls.append((method, token))
            return responses[token]

        return _fn, calls

    def test_봇_토큰으로_바로_찾으면_사용자_토큰을_안_쓴다(self) -> None:
        call, calls = self._call({
            "봇토큰": {"ok": True, "messages": [{"ts": "1.1", "text": "본문"}]},
        })
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result == LookupResult(ok=True, message={"ts": "1.1", "text": "본문"})
        assert calls == [("conversations.replies", "봇토큰")]

    def test_미초대_공개채널은_사용자_토큰으로_재조회한다(self) -> None:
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

    def test_사용자_토큰_미설정이면_사유를_남기고_물러선다(self) -> None:
        call, calls = self._call({"봇토큰": {"ok": False, "error": "not_in_channel"}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="")
        assert result.ok is False
        assert "not_in_channel" in result.reason
        assert "사용자 토큰" in result.reason
        assert calls == [("conversations.replies", "봇토큰")]

    def test_채널_보임과_무관한_오류는_사용자_토큰으로_재시도하지_않는다(self) -> None:
        call, calls = self._call({"봇토큰": {"ok": False, "error": "rate_limited"}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert "rate_limited" in result.reason
        assert calls == [("conversations.replies", "봇토큰")]

    def test_둘_다_실패하면_둘_다의_사유를_남긴다(self) -> None:
        call, _ = self._call({
            "봇토큰": {"ok": False, "error": "not_in_channel"},
            "사용자토큰": {"ok": False, "error": "invalid_auth"},
        })
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰", user_token="사용자토큰")
        assert result.ok is False
        assert "not_in_channel" in result.reason
        assert "invalid_auth" in result.reason

    def test_봇_토큰도_사용자_토큰도_없으면_그렇게_말한다(self) -> None:
        call, calls = self._call({})
        result = lookup_message(call, "C1", "1.1", bot_token="", user_token="")
        assert result.ok is False
        assert calls == []

    def test_그_ts_의_메시지를_못_찾으면_사유를_남긴다(self) -> None:
        call, _ = self._call({"봇토큰": {"ok": True, "messages": [{"ts": "9.9", "text": "다른 글"}]}})
        result = lookup_message(call, "C1", "1.1", bot_token="봇토큰")
        assert result.ok is False
        assert "찾지 못했다" in result.reason

    def test_thread_ts_가_있으면_부모_ts_를_앵커로_조회한다(self) -> None:
        seen = {}

        def _fn(method, params, token):
            seen.update(params)
            return {"ok": True, "messages": [{"ts": "1.2", "text": "답글"}]}

        result = lookup_message(_fn, "C1", "1.2", thread_ts="1.1", bot_token="봇토큰")
        assert result.ok is True
        assert seen["ts"] == "1.1"  # anchor on the thread parent for conversations.replies
        assert seen["latest"] == "1.2"  # pin the target message itself with latest/oldest
        assert seen["oldest"] == "1.2"


class Test도구_핸들러:
    def test_정상_조회는_채널과_재구성_결과를_낸다(self) -> None:
        def _call(method, params, token):
            return {"ok": True, "messages": [{"ts": "1.1", "text": "", "attachments": GRAFANA_ATTACHMENTS}]}

        out = handle_lookup({"channel": "C1", "ts": "1.1"}, call=_call, bot_token="봇", user_token="")
        assert out["channel"] == "C1"
        assert len(out["attachments_text"]) == 1

    def test_실패하면_error_키_하나만_낸다(self) -> None:
        def _call(method, params, token):
            return {"ok": False, "error": "not_in_channel"}

        out = handle_lookup({"channel": "C1", "ts": "1.1"}, call=_call, bot_token="봇", user_token="")
        assert set(out) == {"error"}
        assert "not_in_channel" in out["error"]

    def test_도구_목록에_조회_도구가_하나_있다(self) -> None:
        names = [t["name"] for t in TOOLS]
        assert "slack_message_lookup" in names
        tool = next(t for t in TOOLS if t["name"] == "slack_message_lookup")
        assert set(tool["inputSchema"]["required"]) == {"channel", "ts"}


class Test사용자_토큰_자격:
    """user_token resolves with the same precedence as bot_token/app_token
    (argument > environment variable > file)."""

    def _해석기(self, tmp_path: Path, env: dict | None = None) -> CredentialResolver:
        return CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=None, env=env or {},
        )

    def test_환경변수로_읽는다(self, tmp_path: Path) -> None:
        resolver = self._해석기(tmp_path, env={USER_TOKEN_ENV: "오너토큰"})
        assert resolver.user_token() == "오너토큰"

    def test_파일에서도_읽는다(self, tmp_path: Path) -> None:
        import json

        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "봇", "user_token": "오너파일토큰"}), encoding="utf-8")
        path.chmod(0o600)
        assert self._해석기(tmp_path).user_token() == "오너파일토큰"

    def test_설정_안_하면_빈_문자열이다(self, tmp_path: Path) -> None:
        assert self._해석기(tmp_path).user_token() == ""

    def test_인자가_가장_앞이다(self, tmp_path: Path) -> None:
        resolver = self._해석기(tmp_path, env={USER_TOKEN_ENV: "환경값"})
        assert resolver.user_token(given="인자값") == "인자값"


class Test링크된스레드_attachments_폴백:
    """A link whose live lookup failed rebuilds the body from the unfurl attachments the
    event already carried (a link shared from a private channel the bot was not invited to)."""

    MSG_LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    class _실패하는_대역:
        def read_thread(self, channel: str, thread_ts: str, before_ts: object = None) -> TranscriptRead:
            return TranscriptRead(body="", read_ok=False)

    def _reader(self) -> LinkedThreadReader:
        return LinkedThreadReader(
            transcript=self._실패하는_대역(), channel_name=lambda c: "테스트", max_links=3,
        )

    def test_조회_실패해도_첨부로_본문을_되살린다(self) -> None:
        reader = self._reader()
        out = reader.of(self.MSG_LINK, self_channel="C099", attachments=UNFURL_ATTACHMENTS)
        assert out == (LinkedThread(name="테스트", body="허지우님 요청 본문 전체", read_ok=True),)

    def test_맞는_첨부가_없으면_그대로_읽기_실패다(self) -> None:
        reader = self._reader()
        다른_채널_첨부 = [{**UNFURL_ATTACHMENTS[0], "from_url": "https://example.slack.com/archives/C0OTHER000/p1788253544408049"}]
        out = reader.of(self.MSG_LINK, self_channel="C099", attachments=다른_채널_첨부)
        assert out == (LinkedThread(name="테스트", body="", read_ok=False),)

    def test_attachments_를_안_주면_기존과_같다(self) -> None:
        reader = self._reader()
        assert reader.of(self.MSG_LINK, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))
