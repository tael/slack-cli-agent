"""Env overrides of the finish review against the built-in defaults."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from hook_support import run_hook

from slack_cli_agent.core.wiring.catchup import CatchupWiring
from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard.finish_env_diff import alert_loosened, env_differences, loosened


def _diffs(env: dict[str, str]) -> dict[str, tuple[str, str, bool]]:
    return {d.name: (d.default, d.effective, d.loosens) for d in env_differences(env)}


class TestEnvDifferences:
    def test_no_override_and_an_override_equal_to_the_default_are_silent(self) -> None:
        assert env_differences({}) == []
        assert env_differences({"SCA_FINISH_RULE_MODES": "left_pending=log,offer=log"}) == []

    def test_rule_mode_direction(self) -> None:
        env = {"SCA_FINISH_RULE_MODES": "fix_unverified=log,left_pending=block,nothing=log"}
        assert _diffs(env) == {
            "mode:fix_unverified": ("block", "log", True),
            "mode:left_pending": ("log", "block", False),
        }

    def test_quality_mode_block_is_a_tightening(self) -> None:
        assert _diffs({"SCA_FINISH_QUALITY_MODE": "block"})["quality_mode"] == ("observe", "block", False)
        assert loosened({"SCA_FINISH_QUALITY_MODE": "block"}) == []

    def test_rewrite_budget_direction(self) -> None:
        assert _diffs({"SCA_FINISH_REWRITE_BUDGET": "0"}) == {"rewrite_budget": ("2", "0", True)}
        assert _diffs({"SCA_FINISH_REWRITE_BUDGET": "5"}) == {"rewrite_budget": ("2", "5", False)}

    def test_rule_cap_direction(self) -> None:
        assert _diffs({"SCA_FINISH_VERIFY_MAX_BLOCKS": "3"}) == {"cap:verify": ("none", "3", True)}
        assert _diffs({"SCA_PLAN_CHECK_MAX_BLOCKS": "0"}) == {
            "cap:plan_check": ("1", "0", True), "cap:plan_output": ("1", "0", True),
        }

    def test_the_verify_cap_the_bot_sets_on_owner_turns_is_a_default(self) -> None:
        assert env_differences({"SCA_FINISH_VERIFY_MAX_BLOCKS": "1", "TURN_TIER": "owner"}) == []
        assert _diffs({"SCA_FINISH_VERIFY_MAX_BLOCKS": "0", "TURN_TIER": "owner"}) == {
            "cap:verify": ("1", "0", True),
        }

    def test_verify_off_and_output_check(self) -> None:
        assert _diffs({"SCA_FINISH_VERIFY": "off"}) == {"verify": ("on", "off", True)}
        assert _diffs({"SCA_PLAN_OUTPUT_CHECK": "block"}) == {"output_check": ("off", "block", False)}

    def test_loosened_keeps_only_the_loosening_ones(self) -> None:
        env = {"SCA_FINISH_VERIFY": "0", "SCA_FINISH_REWRITE_BUDGET": "9"}
        assert loosened(env) == ["verify: on -> off"]


class TestAlert:
    def test_loosening_is_sent_once_with_each_item(self) -> None:
        sent: list[str] = []
        alert_loosened({"SCA_FINISH_RULE_MODES": "fix_unverified=log"}, sent.append)
        assert len(sent) == 1 and "mode:fix_unverified: block -> log" in sent[0]

    def test_nothing_is_sent_without_loosening(self) -> None:
        sent: list[str] = []
        alert_loosened({"SCA_FINISH_REWRITE_BUDGET": "9"}, sent.append)
        assert sent == []


def test_the_stop_hook_records_loosening(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({
        "type": "user", "uuid": "u1", "message": {"role": "user", "content": "확인해줘"},
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    state = tmp_path / "state"
    env = {
        "FINISH_HOOK_STATE_DIR": str(state),
        "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
        "SCA_FINISH_VERIFY": "0",
        "SCA_FINISH_RULE_MODES": "fix_unverified=log",
    }

    run_hook(finish_hook.HOOK_SCRIPT, {
        "session_id": "env-1", "transcript_path": str(transcript), "last_assistant_message": "확인함.",
    }, env)

    log = (state / "finish-hook-verify.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in log.splitlines()]
    assert [r["env_loosened"] for r in rows if "env_loosened" in r] == [
        ["mode:fix_unverified: block -> log", "verify: on -> off"],
    ]


class TestWorkerStartAlert:
    def _run_once(self, owner: str, env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        sent: list[str] = []
        app = SimpleNamespace(
            _profile=SimpleNamespace(owner_user_id=owner), _notify_owner=sent.append,
            _settings=SimpleNamespace(catchup_grace_sec=1.0), channel_ids=list,
        )
        worker = SimpleNamespace(catch_up=lambda ids: SimpleNamespace(missed=[]))
        runner = CatchupWiring(cast(Any, app)).startup_runner(cast(Any, worker))
        runner._task()
        runner._task()
        return sent

    def test_the_owner_is_told_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert len(self._run_once("U_OWNER", {"SCA_FINISH_VERIFY": "0"}, monkeypatch)) == 1

    def test_no_owner_means_no_alert(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run_once("", {"SCA_FINISH_VERIFY": "0"}, monkeypatch) == []
