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
import urllib.error
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "test_channel_probe", Path(__file__).resolve().parents[2] / "tools" / "test-channel-probe.py"
)
assert _SPEC and _SPEC.loader
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)


@pytest.fixture(autouse=True)
def close_http_errors(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """An HTTPError built without a body wraps a temporary file that warns when collected unclosed."""
    made: list[urllib.error.HTTPError] = []
    original_init = urllib.error.HTTPError.__init__

    def tracking_init(self: urllib.error.HTTPError, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(urllib.error.HTTPError, "__init__", tracking_init)
    yield
    for error in made:
        error.close()


class TestTargetChannel:
    def test_uses_the_profile_troubleshoot_channel(self) -> None:
        assert probe.target_channel({"troubleshoot_channel": "C111"}) == "C111"

    def test_rejects_if_empty(self) -> None:
        """Posting with an empty value leaves Slack not knowing where to send it. Passing over it
        silently ends without knowing which channel it went to.
        """
        with pytest.raises(SystemExit):
            probe.target_channel({"troubleshoot_channel": ""})

    def test_rejects_even_without_key(self) -> None:
        with pytest.raises(SystemExit):
            probe.target_channel({})


class TestMentionPhrasing:
    def test_prepends_bot_id(self) -> None:
        assert probe.mention_text("U9", "지금 시각은") == "<@U9> 지금 시각은"


class TestResultVerdict:
    """The bot reports processing state with reactions; that mark is the result."""

    def test_done(self) -> None:
        assert probe.outcome_of(["eyes", "white_check_mark"]) == probe.DONE

    def test_failure(self) -> None:
        assert probe.outcome_of(["x"]) == probe.FAILED

    def test_silence_is_also_completion(self) -> None:
        """The mark of mark_silent: it ended quietly because there was nothing to answer, not
        because it never woke.
        """
        assert probe.outcome_of(["zipper_mouth_face"]) == probe.SILENT

    def test_standby_also_counts_as_running(self) -> None:
        """The mark of mark_waiting. Not knowing it, the normal path would read as no reaction
        and wait until the timeout.
        """
        assert probe.outcome_of(["hourglass"]) == probe.WAITING

    def test_handed_over_to_watch_is_not_done(self) -> None:
        assert probe.outcome_of(["mag"]) == probe.WATCHING

    def test_still_running(self) -> None:
        assert probe.outcome_of(["eyes"]) == probe.RUNNING

    def test_not_woken_up_when_there_is_no_marker(self) -> None:
        """This decision is the tool's reason to exist. A mention that never reached the bot and
        a bot that failed are fixed in different places.
        """
        assert probe.outcome_of([]) == probe.NO_REACTION

    def test_final_marker_beats_progress_marker(self) -> None:
        """A reaction array has no time order. Priority decides."""
        assert probe.outcome_of(["white_check_mark", "eyes"]) == probe.DONE

    def test_failure_comes_before_done(self) -> None:
        """Normally only one final mark remains, so seeing both is an anomaly.
        The worse one is used then.
        """
        assert probe.outcome_of(["white_check_mark", "x"]) == probe.FAILED

    def test_reads_the_marker_name_from_the_package(self) -> None:
        """If the tool wrote emoji names separately, they would drift from the bot-side constants."""
        from slack_cli_agent.slack.reactions import DONE_EMOJI, SILENT_MARK_EMOJI

        assert probe.outcome_of([SILENT_MARK_EMOJI]) == probe.SILENT
        assert set(DONE_EMOJI) <= {name for name, _ in probe.OUTCOMES}


class TestBotNameValidation:
    """The name is attached to a path as is. Without validation a JSON outside the profile
    could be read and sent to any channel, and the safeguard of not taking the channel as
    an argument would mean nothing.
    """

    def test_a_normal_name_passes(self) -> None:
        assert probe.check_name("shinji") == "shinji"

    @pytest.mark.parametrize("bad_name", ["../secret", "a/b", "", "이름", "a.b"])
    def test_rejects_name_mixed_with_path(self, bad_name: str) -> None:
        with pytest.raises(SystemExit):
            probe.check_name(bad_name)


class TestExitCode:
    """Automation must be able to tell causes apart. Exiting 1 for all would make a bot
    failure, a mention that never arrived and a timeout look the same.
    """

    def test_completion_is_0(self) -> None:
        assert probe.exit_code(probe.DONE) == 0
        assert probe.exit_code(probe.SILENT) == 0

    def test_bot_failure_is_1(self) -> None:
        assert probe.exit_code(probe.FAILED) == 1

    def test_no_reaction_is_separated_out(self) -> None:
        assert probe.exit_code(probe.NO_REACTION) == 3

    def test_unfinished_is_separated_out(self) -> None:
        assert probe.exit_code(probe.WATCHING) == 4
        assert probe.exit_code(probe.RUNNING) == 4


class TestThreadReading:
    def test_slack_error_is_not_read_as_no_reaction(self, monkeypatch) -> None:
        """Reading a permission or rate limit error as no mark would leave the cause unrecorded
        and wait until the timeout.
        """
        monkeypatch.setattr(probe, "_get", lambda url, token, cookie: {
            "ok": False, "error": "channel_not_found"})
        with pytest.raises(SystemExit):
            probe.thread_state("C1", "1.1", "t", "c")

    def test_picks_only_bot_replies(self, monkeypatch) -> None:
        """A post a person wrote in the same thread must not be presented as the bot's reply."""
        monkeypatch.setattr(probe, "_get", lambda url, token, cookie: {
            "ok": True,
            "messages": [
                {"reactions": [{"name": "white_check_mark"}]},
                {"bot_id": "B1", "ts": "2.2", "text": "봇 답"},
                {"user": "U1", "text": "사람 글"},
            ],
        })
        result, answer = probe.thread_state("C1", "1.1", "t", "c")
        assert result == probe.DONE
        assert [text for _ts, text in answer] == ["봇 답"]


class TestTransientErrorRetry:
    """A transient Slack HTTP 500 must not be recorded as a bot failure."""

    def test_server_error_is_retried(self) -> None:
        import urllib.error

        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            if len(attempt) < 2:
                raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]
            return "ok"

        assert probe.call_with_retry(call, sleep=lambda _: None) == "ok"
        assert len(attempt) == 2

    def test_connection_failure_is_also_retried(self) -> None:
        import urllib.error

        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            if len(attempt) < 3:
                raise urllib.error.URLError("연결 안 됨")
            return "ok"

        assert probe.call_with_retry(call, sleep=lambda _: None) == "ok"

    def test_malformed_request_is_not_redone(self) -> None:
        """A 400 is the same on retry. Retrying only delays the cause from showing."""
        import urllib.error

        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            raise urllib.error.HTTPError("u", 400, "bad", {}, None)  # type: ignore[arg-type]

        with pytest.raises(urllib.error.HTTPError):
            probe.call_with_retry(call, sleep=lambda _: None)
        assert len(attempt) == 1

    def test_raises_as_send_failure_when_exceeding_the_limit(self) -> None:
        """Must be an exception distinct from a bot failure. Raised as is it becomes exit code 1,
        looking the same as the bot failing to answer.
        """
        import urllib.error

        def call() -> str:
            raise urllib.error.HTTPError("u", 503, "err", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed):
            probe.call_with_retry(call, attempts=2, sleep=lambda _: None)

    def test_the_last_error_is_left_in_the_message(self) -> None:
        """Without what made it fail, nothing can be done except measuring again."""
        import urllib.error

        def call() -> str:
            raise urllib.error.HTTPError("u", 503, "서버 오류", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed) as capture:
            probe.call_with_retry(call, attempts=2, sleep=lambda _: None)
        assert "503" in str(capture.value)

    def test_the_exit_code_of_a_send_failure_differs_from_a_bot_failure(self) -> None:
        assert probe.TRANSPORT_EXIT not in (0, 1, 3, 4)


class TestPostIsNotRepeated:
    """Slack states that on internal_error some operations may already have succeeded.
    Reading a 500 as "not posted" and posting again sends the same mention twice and
    the bot handles both.
    """

    def test_writes_only_once(self) -> None:
        import urllib.error

        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]

        with pytest.raises(probe.TransportFailed):
            probe.call_with_retry(call, attempts=1, sleep=lambda _: None)
        assert len(attempt) == 1

    def test_post_call_is_sent_without_retry(self, monkeypatch) -> None:
        this_item = {}

        def fake(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            this_item["attempts"] = attempts
            return {"ok": True, "ts": "1.1"}

        monkeypatch.setattr(probe, "call_with_retry", fake)
        probe._post("chat.postMessage", {"channel": "C1"}, "t")
        assert this_item["attempts"] == 1

    def test_a_lookup_call_is_retried(self, monkeypatch) -> None:
        this_item = {}

        def fake(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            this_item["attempts"] = attempts
            return {"ok": True}

        monkeypatch.setattr(probe, "call_with_retry", fake)
        probe._get("https://x", "t")
        assert this_item["attempts"] > 1

    def test_read_only_call_is_retried(self, monkeypatch) -> None:
        """auth.test is not a write. Only writes are blocked, not all POSTs."""
        this_item = {}

        def fake(call, attempts=probe.RETRY_ATTEMPTS, delay=0.0, sleep=None):
            this_item["attempts"] = attempts
            return {"ok": True, "user_id": "U1"}

        monkeypatch.setattr(probe, "call_with_retry", fake)
        probe._post("auth.test", {}, "t")
        assert this_item["attempts"] > 1


class TestWaitTime:
    def test_429_waits_for_time_slack_specified(self) -> None:
        import urllib.error

        remainder_times: list[float] = []
        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            if len(attempt) < 2:
                raise urllib.error.HTTPError("u", 429, "slow", {"Retry-After": "7"}, None)  # type: ignore[arg-type]
            return "ok"

        assert probe.call_with_retry(call, delay=3, sleep=remainder_times.append) == "ok"
        assert remainder_times == [7.0]

    def test_no_given_time_uses_default_interval(self) -> None:
        import urllib.error

        remainder_times: list[float] = []
        attempt: list[int] = []

        def call() -> str:
            attempt.append(1)
            if len(attempt) < 2:
                raise urllib.error.HTTPError("u", 500, "err", {}, None)  # type: ignore[arg-type]
            return "ok"

        probe.call_with_retry(call, delay=3, sleep=remainder_times.append)
        assert remainder_times == [3]


class TestCarriesThroughToShutdown:
    def test_exits_with_code_5_when_slack_unreachable(self, monkeypatch) -> None:
        """A test that only looks at the constant passes even if the real exit path is cut."""
        def raised(argv: list[str]) -> None:
            raise probe.TransportFailed("못 닿았다")

        monkeypatch.setattr(probe, "main", raised)
        with pytest.raises(SystemExit) as capture:
            probe.run(["probe", "shinji", "질문"])
        assert capture.value.code == probe.TRANSPORT_EXIT


class TestLeavesNoCheckTrace:
    """Frequent probes fill the test channel with the same question; the check stays, the leftovers are removed."""

    def _erased_item(self, monkeypatch) -> list[tuple[str, str]]:
        erased_item: list[tuple[str, str]] = []

        def fake_post_call(method, payload, token):
            if method == "chat.delete":
                erased_item.append((str(payload["channel"]), str(payload["ts"])))
            return {"ok": True}

        monkeypatch.setattr(probe, "_post", fake_post_call)
        return erased_item

    def test_on_completion_deletes_mention_and_response(self, monkeypatch) -> None:
        erased_item = self._erased_item(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2", "3.3"], probe.DONE, "poster", "target")
        assert erased_item == [("C1", "2.2"), ("C1", "3.3"), ("C1", "1.1")]

    def test_silence_is_completion_so_it_is_cleared(self, monkeypatch) -> None:
        erased_item = self._erased_item(monkeypatch)
        probe.clear_probe("C1", "1.1", [], probe.SILENT, "poster", "target")
        assert erased_item == [("C1", "1.1")]

    def test_keeps_if_failure(self, monkeypatch) -> None:
        """A person must look at the cause. Deleting would lose what went wrong."""
        erased_item = self._erased_item(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.FAILED, "poster", "target")
        assert erased_item == []

    def test_it_is_left_even_without_reactions(self, monkeypatch) -> None:
        erased_item = self._erased_item(monkeypatch)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.NO_REACTION, "poster", "target")
        assert erased_item == []

    def test_a_failure_while_deleting_does_not_change_the_review_verdict(self, monkeypatch) -> None:
        """Cleanup is incidental. A failure to delete must not flip the check to failure."""
        def raising_post(method, payload, token):
            raise SystemExit("chat.delete 실패 : message_not_found")

        monkeypatch.setattr(probe, "_post", raising_post)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.DONE, "poster", "target")

    def test_the_response_is_deleted_with_that_bots_token(self, monkeypatch) -> None:
        """A bot token can only delete posts it made itself."""
        used_token: list[tuple[str, str]] = []

        def fake_post_call(method, payload, token):
            if method == "chat.delete":
                used_token.append((str(payload["ts"]), token))
            return {"ok": True}

        monkeypatch.setattr(probe, "_post", fake_post_call)
        probe.clear_probe("C1", "1.1", ["2.2"], probe.DONE, "poster", "target")
        assert used_token == [("2.2", "target"), ("1.1", "poster")]


class TestStateDirectoryFollowsProfile:
    """A bot whose state_dir differs from ~/.<name> must still have its token found."""

    def _repo(self, tmp_path, monkeypatch, profiles):
        import json
        (tmp_path / "profiles").mkdir()
        for name, data in profiles.items():
            (tmp_path / "profiles" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(probe, "REPO", tmp_path)
        monkeypatch.setenv("SLACK_CLI_AGENT_PROFILE_DIR", str(tmp_path / "installed-profiles"))

    def _token_dir(self, path, token):
        path.mkdir(parents=True)
        (path / ".slack_bot_token").write_text(token, encoding="utf-8")

    def test_reads_the_token_from_profile_state_dir(self, tmp_path, monkeypatch) -> None:
        state = tmp_path / "state-a"
        self._token_dir(state, "xoxb-a")
        self._repo(tmp_path, monkeypatch, {"alpha": {"state_dir": str(state)}})
        assert probe._token_of("alpha") == "xoxb-a"

    def test_without_state_dir_it_looks_at_the_dot_name_in_home(self, tmp_path, monkeypatch) -> None:
        self._repo(tmp_path, monkeypatch, {})
        monkeypatch.setattr(probe.Path, "home", classmethod(lambda cls: tmp_path))
        self._token_dir(tmp_path / ".beta", "xoxb-b")
        assert probe._token_of("beta") == "xoxb-b"

    def test_mentioned_bot_uses_designated_candidate_first_and_leaves_itself_out(self, tmp_path, monkeypatch) -> None:
        mine, extra, other = tmp_path / "mine", tmp_path / "extra", tmp_path / "other"
        for d, tok in ((mine, "xoxb-mine"), (extra, "xoxb-extra"), (other, "xoxb-other")):
            self._token_dir(d, tok)
        self._repo(tmp_path, monkeypatch, {
            "alpha": {"state_dir": str(mine), "probe_poster_state_dirs": [str(extra)]},
            "gamma": {"state_dir": str(other)},
        })
        assert probe._poster_token("alpha") == "xoxb-extra"

    def test_without_a_designated_candidate_another_profile_is_used(self, tmp_path, monkeypatch) -> None:
        mine, other = tmp_path / "mine", tmp_path / "other"
        self._token_dir(mine, "xoxb-mine")
        self._token_dir(other, "xoxb-other")
        self._repo(tmp_path, monkeypatch, {
            "alpha": {"state_dir": str(mine)}, "gamma": {"state_dir": str(other)},
        })
        assert probe._poster_token("alpha") == "xoxb-other"
