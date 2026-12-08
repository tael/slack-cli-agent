"""tools/test-channel-probe.py: puts a mention in the test channel and reads the result.

A mention is received by from_app_mention, which does not filter on bot_id
(MessageKind.is_human, which does, is on the from_message side), so a mention
posted with another bot's token wakes the target bot.

The target channel is the profile's troubleshoot_channel. Channel IDs are
organisation-specific, so the script must not default them, and taking one as
an argument could send it to a production channel.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "test_channel_probe", Path(__file__).resolve().parents[2] / "tools" / "test-channel-probe.py"
)
assert _SPEC and _SPEC.loader
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)


class Test대상_채널:
    def test_프로필의_troubleshoot_channel_을_쓴다(self) -> None:
        assert probe.target_channel({"troubleshoot_channel": "C111"}) == "C111"

    def test_비어_있으면_거부한다(self) -> None:
        """Posting with an empty value leaves Slack not knowing where to send it. Passing over it
        silently ends without knowing which channel it went to.
        """
        with pytest.raises(SystemExit):
            probe.target_channel({"troubleshoot_channel": ""})

    def test_키가_없어도_거부한다(self) -> None:
        with pytest.raises(SystemExit):
            probe.target_channel({})


class Test멘션_문구:
    def test_봇_id_를_앞에_붙인다(self) -> None:
        assert probe.mention_text("U9", "지금 시각은") == "<@U9> 지금 시각은"


class Test결과_판정:
    """The bot reports processing state with reactions; that mark is the result."""

    def test_완료(self) -> None:
        assert probe.outcome_of(["eyes", "white_check_mark"]) == probe.DONE

    def test_실패(self) -> None:
        assert probe.outcome_of(["x"]) == probe.FAILED

    def test_침묵도_완결이다(self) -> None:
        """The mark of mark_silent: it ended quietly because there was nothing to answer, not
        because it never woke.
        """
        assert probe.outcome_of(["zipper_mouth_face"]) == probe.SILENT

    def test_대기도_도는_중이다(self) -> None:
        """The mark of mark_waiting. Not knowing it, the normal path would read as no reaction
        and wait until the timeout.
        """
        assert probe.outcome_of(["hourglass"]) == probe.WAITING

    def test_감시로_넘어간_것은_완료가_아니다(self) -> None:
        assert probe.outcome_of(["mag"]) == probe.WATCHING

    def test_아직_도는_중(self) -> None:
        assert probe.outcome_of(["eyes"]) == probe.RUNNING

    def test_표식이_없으면_안_깨어난_것이다(self) -> None:
        """This decision is the tool's reason to exist. A mention that never reached the bot and
        a bot that failed are fixed in different places.
        """
        assert probe.outcome_of([]) == probe.NO_REACTION

    def test_최종_표식이_진행_표식을_이긴다(self) -> None:
        """A reaction array has no time order. Priority decides."""
        assert probe.outcome_of(["white_check_mark", "eyes"]) == probe.DONE

    def test_실패가_완료보다_앞선다(self) -> None:
        """Normally only one final mark remains, so seeing both is an anomaly.
        The worse one is used then.
        """
        assert probe.outcome_of(["white_check_mark", "x"]) == probe.FAILED

    def test_표식_이름을_패키지에서_읽는다(self) -> None:
        """If the tool wrote emoji names separately, they would drift from the bot-side constants."""
        from slack_cli_agent.slack.reactions import DONE_EMOJI, SILENT_MARK_EMOJI

        assert probe.outcome_of([SILENT_MARK_EMOJI]) == probe.SILENT
        assert set(DONE_EMOJI) <= {name for name, _ in probe.OUTCOMES}


class Test봇_이름_검증:
    """The name is attached to a path as is. Without validation a JSON outside the profile
    could be read and sent to any channel, and the safeguard of not taking the channel as
    an argument would mean nothing.
    """

    def test_정상_이름은_통과한다(self) -> None:
        assert probe.check_name("shinji") == "shinji"

    @pytest.mark.parametrize("나쁜이름", ["../secret", "a/b", "", "이름", "a.b"])
    def test_경로가_섞인_이름은_거부한다(self, 나쁜이름: str) -> None:
        with pytest.raises(SystemExit):
            probe.check_name(나쁜이름)


class Test종료코드:
    """Automation must be able to tell causes apart. Exiting 1 for all would make a bot
    failure, a mention that never arrived and a timeout look the same.
    """

    def test_완결은_0이다(self) -> None:
        assert probe.exit_code(probe.DONE) == 0
        assert probe.exit_code(probe.SILENT) == 0

    def test_봇_실패는_1이다(self) -> None:
        assert probe.exit_code(probe.FAILED) == 1

    def test_반응_없음은_따로_가른다(self) -> None:
        assert probe.exit_code(probe.NO_REACTION) == 3

    def test_미완결은_따로_가른다(self) -> None:
        assert probe.exit_code(probe.WATCHING) == 4
        assert probe.exit_code(probe.RUNNING) == 4


class Test스레드_읽기:
    def test_슬랙_오류를_반응_없음으로_읽지_않는다(self, monkeypatch) -> None:
        """Reading a permission or rate limit error as no mark would leave the cause unrecorded
        and wait until the timeout.
        """
        monkeypatch.setattr(probe, "_get", lambda url, token, cookie: {
            "ok": False, "error": "channel_not_found"})
        with pytest.raises(SystemExit):
            probe.thread_state("C1", "1.1", "t", "c")

    def test_봇_답만_고른다(self, monkeypatch) -> None:
        """A post a person wrote in the same thread must not be presented as the bot's reply."""
        monkeypatch.setattr(probe, "_get", lambda url, token, cookie: {
            "ok": True,
            "messages": [
                {"reactions": [{"name": "white_check_mark"}]},
                {"bot_id": "B1", "ts": "2.2", "text": "봇 답"},
                {"user": "U1", "text": "사람 글"},
            ],
        })
        결과, 답 = probe.thread_state("C1", "1.1", "t", "c")
        assert 결과 == probe.DONE
        assert [text for _ts, text in 답] == ["봇 답"]


class Test일시_오류_재시도:
    """A transient Slack HTTP 500 must not be recorded as a bot failure."""

    def test_서버_오류는_다시_해_본다(self) -> None:
        import urllib.error

        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            if len(시도) < 2:
                raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]
            return "ok"

        assert probe.call_with_retry(호출, sleep=lambda _: None) == "ok"
        assert len(시도) == 2

    def test_연결_실패도_다시_해_본다(self) -> None:
        import urllib.error

        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            if len(시도) < 3:
                raise urllib.error.URLError("연결 안 됨")
            return "ok"

        assert probe.call_with_retry(호출, sleep=lambda _: None) == "ok"

    def test_요청이_잘못된_것은_다시_안_한다(self) -> None:
        """A 400 is the same on retry. Retrying only delays the cause from showing."""
        import urllib.error

        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            raise urllib.error.HTTPError("u", 400, "bad", {}, None)  # type: ignore[arg-type]

        with pytest.raises(urllib.error.HTTPError):
            probe.call_with_retry(호출, sleep=lambda _: None)
        assert len(시도) == 1

    def test_한도를_넘기면_전송_실패로_올린다(self) -> None:
        """Must be an exception distinct from a bot failure. Raised as is it becomes exit code 1,
        looking the same as the bot failing to answer.
        """
        import urllib.error

        def 호출() -> str:
            raise urllib.error.HTTPError("u", 503, "err", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed):
            probe.call_with_retry(호출, attempts=2, sleep=lambda _: None)

    def test_마지막_오류를_메시지에_남긴다(self) -> None:
        """Without what made it fail, nothing can be done except measuring again."""
        import urllib.error

        def 호출() -> str:
            raise urllib.error.HTTPError("u", 503, "서버 오류", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed) as 잡힘:
            probe.call_with_retry(호출, attempts=2, sleep=lambda _: None)
        assert "503" in str(잡힘.value)

    def test_전송_실패의_종료코드는_봇_실패와_다르다(self) -> None:
        assert probe.TRANSPORT_EXIT not in (0, 1, 3, 4)


class Test게시는_다시_안_한다:
    """Slack states that on internal_error some operations may already have succeeded.
    Reading a 500 as "not posted" and posting again sends the same mention twice and
    the bot handles both.
    """

    def test_쓰기는_한_번만_한다(self) -> None:
        import urllib.error

        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed):
            probe.call_with_retry(호출, attempts=1, sleep=lambda _: None)
        assert len(시도) == 1

    def test_게시_호출은_재시도_없이_보낸다(self, monkeypatch) -> None:
        본 = {}

        def 가짜(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            본["attempts"] = attempts
            return {"ok": True, "ts": "1.1"}

        monkeypatch.setattr(probe, "call_with_retry", 가짜)
        probe._post("chat.postMessage", {"channel": "C1"}, "t")
        assert 본["attempts"] == 1

    def test_조회_호출은_재시도한다(self, monkeypatch) -> None:
        본 = {}

        def 가짜(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            본["attempts"] = attempts
            return {"ok": True}

        monkeypatch.setattr(probe, "call_with_retry", 가짜)
        probe._get("https://x", "t")
        assert 본["attempts"] > 1

    def test_읽기_전용_호출은_재시도한다(self, monkeypatch) -> None:
        """auth.test is not a write. Only writes are blocked, not all POSTs."""
        본 = {}

        def 가짜(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            본["attempts"] = attempts
            return {"ok": True, "user_id": "U1"}

        monkeypatch.setattr(probe, "call_with_retry", 가짜)
        probe._post("auth.test", {}, "t")
        assert 본["attempts"] > 1


class Test대기_시간:
    def test_429는_슬랙이_알려준_시간을_기다린다(self) -> None:
        import urllib.error

        잔: list[float] = []
        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            if len(시도) < 2:
                raise urllib.error.HTTPError("u", 429, "slow", {"Retry-After": "7"}, None)  # type: ignore[arg-type]
            return "ok"

        assert probe.call_with_retry(호출, delay=3, sleep=잔.append) == "ok"
        assert 잔 == [7.0]

    def test_알려준_시간이_없으면_기본_간격을_쓴다(self) -> None:
        import urllib.error

        잔: list[float] = []
        시도: list[int] = []

        def 호출() -> str:
            시도.append(1)
            if len(시도) < 2:
                raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]
            return "ok"

        probe.call_with_retry(호출, delay=3, sleep=잔.append)
        assert 잔 == [3]


class Test종료까지_이어진다:
    def test_슬랙에_못_닿으면_종료코드_5로_끝난다(self, monkeypatch) -> None:
        """A test that only looks at the constant passes even if the real exit path is cut."""
        def 터짐(argv: list[str]) -> None:
            raise probe.TransportFailed("못 닿았다")

        monkeypatch.setattr(probe, "main", 터짐)
        with pytest.raises(SystemExit) as 잡힘:
            probe.run(["probe", "shinji", "질문"])
        assert 잡힘.value.code == probe.TRANSPORT_EXIT


class Test점검_흔적을_남기지_않는다:
    """Frequent probes fill the test channel with the same question; the check stays, the leftovers are removed."""

    def _지운것(self, monkeypatch) -> list[tuple[str, str]]:
        지운것: list[tuple[str, str]] = []

        def 가짜게시(method, payload, token):
            if method == "chat.delete":
                지운것.append((str(payload["channel"]), str(payload["ts"])))
            return {"ok": True}

        monkeypatch.setattr(probe, "_post", 가짜게시)
        return 지운것

    def test_완결이면_멘션과_답을_지운다(self, monkeypatch) -> None:
        지운것 = self._지운것(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2", "3.3"], probe.DONE, "poster", "target")
        assert 지운것 == [("C1", "2.2"), ("C1", "3.3"), ("C1", "1.1")]

    def test_침묵도_완결이라_지운다(self, monkeypatch) -> None:
        지운것 = self._지운것(monkeypatch)
        probe.clear_probe("C1", "1.1", [], probe.SILENT, "poster", "target")
        assert 지운것 == [("C1", "1.1")]

    def test_실패면_남긴다(self, monkeypatch) -> None:
        """A person must look at the cause. Deleting would lose what went wrong."""
        지운것 = self._지운것(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.FAILED, "poster", "target")
        assert 지운것 == []

    def test_반응이_없어도_남긴다(self, monkeypatch) -> None:
        지운것 = self._지운것(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.NO_REACTION, "poster", "target")
        assert 지운것 == []

    def test_지우다_실패해도_점검_판정을_안_바꾼다(self, monkeypatch) -> None:
        """Cleanup is incidental. A failure to delete must not flip the check to failure."""
        def 터지는게시(method, payload, token):
            raise SystemExit("chat.delete 실패 : message_not_found")

        monkeypatch.setattr(probe, "_post", 터지는게시)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.DONE, "poster", "target")

    def test_답은_그_봇의_토큰으로_지운다(self, monkeypatch) -> None:
        """A bot token can only delete posts it made itself."""
        쓴토큰: list[tuple[str, str]] = []

        def 가짜게시(method, payload, token):
            if method == "chat.delete":
                쓴토큰.append((str(payload["ts"]), token))
            return {"ok": True}

        monkeypatch.setattr(probe, "_post", 가짜게시)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.DONE, "poster", "target")
        assert 쓴토큰 == [("2.2", "target"), ("1.1", "poster")]


class Test상태_디렉터리는_프로필을_따른다:
    """A bot whose state_dir differs from ~/.<name> must still have its token found."""

    def _repo(self, tmp_path, monkeypatch, profiles):
        import json
        (tmp_path / "profiles").mkdir()
        for name, data in profiles.items():
            (tmp_path / "profiles" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(probe, "REPO", tmp_path)

    def _token_dir(self, path, token):
        path.mkdir(parents=True)
        (path / ".slack_bot_token").write_text(token, encoding="utf-8")

    def test_프로필_state_dir_에서_토큰을_읽는다(self, tmp_path, monkeypatch) -> None:
        state = tmp_path / "state-a"
        self._token_dir(state, "xoxb-a")
        self._repo(tmp_path, monkeypatch, {"alpha": {"state_dir": str(state)}})
        assert probe._token_of("alpha") == "xoxb-a"

    def test_state_dir_이_없으면_홈의_점_이름을_본다(self, tmp_path, monkeypatch) -> None:
        self._repo(tmp_path, monkeypatch, {})
        monkeypatch.setattr(probe.Path, "home", classmethod(lambda cls: tmp_path))
        self._token_dir(tmp_path / ".beta", "xoxb-b")
        assert probe._token_of("beta") == "xoxb-b"

    def test_멘션_봇은_지정_후보를_먼저_쓰고_자기는_뺀다(self, tmp_path, monkeypatch) -> None:
        mine, extra, other = tmp_path / "mine", tmp_path / "extra", tmp_path / "other"
        for d, tok in ((mine, "xoxb-mine"), (extra, "xoxb-extra"), (other, "xoxb-other")):
            self._token_dir(d, tok)
        self._repo(tmp_path, monkeypatch, {
            "alpha": {"state_dir": str(mine), "probe_poster_state_dirs": [str(extra)]},
            "gamma": {"state_dir": str(other)},
        })
        assert probe._poster_token("alpha") == "xoxb-extra"

    def test_지정_후보가_없으면_다른_프로필을_쓴다(self, tmp_path, monkeypatch) -> None:
        mine, other = tmp_path / "mine", tmp_path / "other"
        self._token_dir(mine, "xoxb-mine")
        self._token_dir(other, "xoxb-other")
        self._repo(tmp_path, monkeypatch, {
            "alpha": {"state_dir": str(mine)}, "gamma": {"state_dir": str(other)},
        })
        assert probe._poster_token("alpha") == "xoxb-other"
