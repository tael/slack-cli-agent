"""The `canary` subcommand: one request through the sim path, judged, one result line on stdout.

The supervisor runs it as a child process so the request is handled by the code
on disk now, not by the code the long-lived supervisor loaded.
"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar, TextIO

from .cli_base import ProfileAwareCommand
from .config.profile import Profile
from .core.jsonl import jsonl_lines
from .reliability.canary import CANARY_PROMPT, PASSED, CanaryResult, classify_canary, result_line
from .sim.runner import SimRequest, SimRunner, _default_application, sim_profile
from .sim.workspace import visible_text
from .storage.atomic_file import write_text_atomic

AUDIT_TAIL_LINES = 200

TurnFn = Callable[..., CanaryResult]


def canary_sim_dir(profile: Profile) -> Path:
    return profile.state_dir.parent / f"{profile.state_dir.name}-canary"


def canary_profile(profile: Profile, model: str) -> Profile:
    """The profile with the turn model swapped in memory; the profile file is not touched."""
    if not model:
        return profile
    spec = dataclasses.replace(profile.primary_engine, model=model)
    return dataclasses.replace(profile, primary_engine=spec)


def pin_channel_model(sim_dir: Path, channel: str, model: str) -> None:
    """Puts `model` on the channel in the sim's copy of channels.json. A channel's own model
    and advisor executor take precedence over the profile's model, so the swap in
    canary_profile alone would leave an expensive channel model in force."""
    path = sim_dir / "channels.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    entry = raw.get(channel) if isinstance(raw, dict) else None
    if not model or not isinstance(entry, dict):
        return
    entry["model"] = model
    advisor = entry.get("advisor")
    if isinstance(advisor, dict):
        advisor.pop("executor", None)
    write_text_atomic(path, json.dumps(raw, ensure_ascii=False, indent=2))


def _audit_row(profile: Profile, sim_dir: Path, message_ts: str) -> dict[str, Any] | None:
    try:
        lines = jsonl_lines(sim_profile(profile, sim_dir).paths.audit_log.read_text(encoding="utf-8"))
    except OSError:
        return None
    for line in reversed(lines[-AUDIT_TAIL_LINES:]):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("message_ts") == message_ts:
            return row
    return None


def run_sim_turn(
    profile: Profile, *, sim_dir: Path, timeout_sec: float, channel: str, text: str
) -> CanaryResult:
    started = time.monotonic()

    def application(sim_profile_: Profile, workspace: Any) -> Any:
        pin_channel_model(sim_dir, channel, profile.primary_engine.model)
        return _default_application(sim_profile_, workspace)

    runner = SimRunner(
        profile, sim_dir=sim_dir, out=io.StringIO(), quiet=True, wait_timeout_sec=timeout_sec,
        application_factory=application,
    )
    result = runner.run(SimRequest(text=text, channel=channel))
    return classify_canary(
        timed_out=result.timed_out,
        reply_texts=[visible_text(m) for m in result.replies],
        audit_row=_audit_row(profile, sim_dir, result.thread_ts),
        elapsed=time.monotonic() - started,
    )


class CanaryCommand(ProfileAwareCommand):
    name: ClassVar[str] = "canary"
    help: ClassVar[str] = "배포 뒤 시험 요청 하나를 가짜 슬랙에서 운영과 같은 경로로 처리하고 판정을 출력한다"

    def __init__(self, turn: TurnFn | None = None) -> None:
        self._turn = turn or run_sim_turn

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--timeout", type=float, default=120.0, help="처리를 기다리는 최대 초")
        parser.add_argument("--model", default="", help="이번 요청의 모델. 비면 프로필 값")
        parser.add_argument("--sim-dir", default=None, help="시험 상태 디렉터리. 기본은 <상태 디렉터리>-canary")

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        sim_dir = Path(args.sim_dir).expanduser() if args.sim_dir else canary_sim_dir(profile)
        result = self._turn(
            canary_profile(profile, args.model),
            sim_dir=sim_dir,
            timeout_sec=args.timeout,
            channel=profile.troubleshoot_channel,
            text=CANARY_PROMPT,
        )
        print(result_line(result), file=stdout)
        return 0 if result.status == PASSED else 1
