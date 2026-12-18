"""Owner DM notices when FallbackEngine switches engines and when the primary recovers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine_support import named
from test_engine import (
    SETTINGS,
    FakeCompleted,
    RecordingEngine,
    codex_profile,
    pass_policy,
    request,
)

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switch_notice import recovery_dm_body, switch_dm_body
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.session.manager import AUTH_FAILURE_REASON, USAGE_LIMIT_REASON


def _resp(**over: Any) -> EngineResponse:
    base: dict[str, Any] = {
        "ok": True, "body": "", "session_id": None, "model_actual": None,
        "elapsed": 0.0, "turns": None, "usage": None,
    }
    base.update(over)
    return EngineResponse(**base)




class TestSwitchDmBody:
    def test_limit_switch_carries_reason_clock_time_and_confirmation_result(self) -> None:
        body = switch_dm_body(
            bot_name="구치파치", from_engine="codex", to_engine="claude",
            reason=USAGE_LIMIT_REASON, detail="weekly limit · resets 3am",
            probe_ok=True, probe_detail="OK", switched_at=1_700_000_000.0,
        )
        assert "구치파치 실행기를 claude 로 바꿨습니다" in body
        assert "구독 한도 소진" in body
        assert "KST" in body
        assert "weekly limit · resets 3am" in body
        assert "전환 확인 : claude 가 응답합니다" in body
        assert "엔진 승인" in body and "엔진 거부" in body

    def test_the_login_expiry_transition_uses_a_different_reason(self) -> None:
        body = switch_dm_body(
            bot_name="구치파치", from_engine="codex", to_engine="claude",
            reason=AUTH_FAILURE_REASON, detail="", probe_ok=True,
            probe_detail="OK", switched_at=1_700_000_000.0,
        )
        assert "로그인 만료" in body
        assert "구독 한도 소진" not in body

    def test_reports_that_the_substitute_cannot_be_used_either_if_confirmation_fails(self) -> None:
        body = switch_dm_body(
            bot_name="구치파치", from_engine="codex", to_engine="claude",
            reason=USAGE_LIMIT_REASON, detail="limit", probe_ok=False,
            probe_detail="연결 거부", switched_at=1_700_000_000.0,
        )
        assert "전환 확인 실패 : 연결 거부" in body
        assert "엔진 승인" not in body

    def test_return_dm_says_it_was_reverted(self) -> None:
        body = recovery_dm_body(
            bot_name="구치파치", primary_engine="codex", recovered_at=1_700_000_000.0,
        )
        assert "구치파치 실행기를 codex 로 되돌렸습니다" in body
        assert "KST" in body




class _Notifier:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self._fail = fail

    def __call__(self, text: str) -> bool:
        if self._fail:
            raise RuntimeError("DM 발송 실패")
        self.sent.append(text)
        return True


def _fallback(tmp_path: Path, *, primary_response=None, secondary_response=None,
              notify=None, clock=None):
    profile = codex_profile(tmp_path)
    primary = named(RecordingEngine, "codex")(profile, SETTINGS, response=primary_response)
    secondary = named(RecordingEngine, "claude")(profile, SETTINGS, response=secondary_response)
    switcher = EngineSwitcher(tmp_path / "engine_state.json")

    def fake_subprocess(cmd, cwd, timeout, env=None):
        return FakeCompleted(stdout="", returncode=0)

    runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
    kwargs: dict[str, Any] = {}
    if notify is not None:
        kwargs["notify"] = notify
    if clock is not None:
        kwargs["clock"] = clock
    engine = FallbackEngine(primary, secondary, switcher, runner, **kwargs)
    return engine, primary, secondary, switcher


class TestSwitchNotifyWiring:
    def _limit_primary(self):
        return _resp(ok=False, body="한도 소진", failure_reason=USAGE_LIMIT_REASON,
                     user_facing=True)

    def test_dm_is_sent_automatically_to_the_owner_when_limit_switching_starts(self, tmp_path: Path) -> None:
        notifier = _Notifier()
        probe = _resp(ok=True, body="OK")
        fallback, _p, _s, switcher = _fallback(
            tmp_path, primary_response=self._limit_primary(),
            secondary_response=probe, notify=notifier)

        fallback.run(request())

        assert switcher.is_switched() is True
        assert len(notifier.sent) == 1
        assert "실행기를 claude 로 바꿨습니다" in notifier.sent[0]
        assert "전환 확인 : claude 가 응답합니다" in notifier.sent[0]

    def test_without_notify_the_switch_happens_and_only_the_send_is_omitted(self, tmp_path: Path) -> None:
        probe = _resp(ok=True, body="OK")
        fallback, _p, _s, switcher = _fallback(
            tmp_path, primary_response=self._limit_primary(), secondary_response=probe)
        fallback.run(request())
        assert switcher.is_switched() is True

    def test_dm_send_exception_does_not_block_switch(self, tmp_path: Path) -> None:
        notifier = _Notifier(fail=True)
        probe = _resp(ok=True, body="OK")
        fallback, _p, _s, switcher = _fallback(
            tmp_path, primary_response=self._limit_primary(),
            secondary_response=probe, notify=notifier)
        fallback.run(request())
        assert switcher.is_switched() is True

    def test_revert_dm_is_sent_on_return(self, tmp_path: Path) -> None:
        notifier = _Notifier()
        recovered = _resp(ok=True, body="다시 됩니다")
        fallback, _p, _s, switcher = _fallback(
            tmp_path, primary_response=recovered, notify=notifier)
        switcher.begin_switch("weekly limit", engine_name="claude")
        switcher.mark_probed(switcher.load()["switched_at"] - 700)

        resp = fallback.run(request())

        assert resp.body == "다시 됩니다"
        assert switcher.is_switched() is False
        assert len(notifier.sent) == 1
        assert "실행기를 codex 로 되돌렸습니다" in notifier.sent[0]
