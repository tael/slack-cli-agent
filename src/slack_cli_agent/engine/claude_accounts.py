"""Ordered Claude account rotation for usage limits.

The account file named by CLAUDE_ACCOUNT_FILE holds one account name. The
environment policy re-reads it every turn, so rewriting that one file moves
the next turn to another account. Only account names are logged, never tokens.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config.profile import Profile
from ..core.timezones import KST
from ..storage.atomic_file import write_text_atomic
from ..storage.json_file import read_json_mapping
from .base import Engine, EngineRequest, EngineResponse, UsageLimit, usage_limit_notice
from .claude_limit_reset import ALL_ACCOUNTS_KEY, MAX_COOLDOWN_SEC, RESET_KEY, reset_epoch
from .environment import ACCOUNT_PIN_ENV, STRICT_ACCOUNT_ENV
from .runner import EngineRunner
from .transcript import ClaudeTranscriptReader
from .warm import MISS_ACCOUNT_ROTATION, WARM_TURNS

log = logging.getLogger(__name__)

#: Cooldown when the limit message names no reset time.
DEFAULT_COOLDOWN_SEC = 1800.0

#: Longest slice of the raw limit message written to the log.
_LOG_DETAIL_CHARS = 500


def parse_accounts(options: Mapping[str, Any]) -> tuple[str, ...]:
    """Account names from engine options; fewer than two means rotation is off."""
    raw = options.get("accounts")
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        return ()
    names: list[str] = []
    for item in raw:
        name = str(item).strip()
        if not name or "/" in name or name.startswith(".") or name in names:
            log.warning("claude 계정 목록에서 쓸 수 없는 이름을 건너뛴다: %r", name)
            continue
        names.append(name)
    return tuple(names) if len(names) > 1 else ()


class ClaudeAccountRotation:
    def __init__(self, accounts: Sequence[str], account_file: Path, state_path: Path,
                 return_interval_sec: float = 600.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.accounts = tuple(accounts)
        self._account_file = account_file
        self._state_path = state_path
        self._interval = return_interval_sec
        self._clock = clock
        self._cooldown_path = state_path.with_name("claude_account_cooldowns.json")
        self._reset_path = state_path.with_name("claude_account_resets.json")

    def current(self) -> str:
        """The configured account the file names; anything else counts as the first."""
        try:
            name = self._account_file.read_text(encoding="utf-8").strip()
        except OSError:
            return self.accounts[0]
        return name if name in self.accounts else self.accounts[0]

    def candidates(self) -> tuple[str, ...]:
        """Accounts to try this turn, in order.

        Away from the first account, the first is tried again once the
        interval has passed since the last attempt on it. The accounts before
        the starting one come last. An account in cooldown is skipped; when
        every one is, all are returned so the engine fallback still gets its
        turn.
        """
        index = self.accounts.index(self.current())
        if index > 0 and self._return_due():
            index = 0
        names = self.accounts[index:] + self.accounts[:index]
        cooling = self._cooling()
        ready = tuple(name for name in names if name not in cooling)
        return ready or names

    def mark_limited(self, name: str, detail: str) -> float:
        """Keeps `name` out of the start of later runs until its limit lifts; returns the cooldown end.

        The end is the reset time the message names, else a default; either
        way bounded, so a misread message cannot bench an account for long.
        """
        now = self._clock()
        until = reset_epoch(detail, now)
        if until is not None:
            resets = {**self._read_future(self._reset_path), name: until}
            write_text_atomic(self._reset_path, json.dumps(resets, ensure_ascii=False) + "\n")
        if until is None:
            until = now + DEFAULT_COOLDOWN_SEC
        until = min(until, now + MAX_COOLDOWN_SEC)
        cooldowns = {**self._read_future(self._cooldown_path), name: until}
        write_text_atomic(self._cooldown_path, json.dumps(cooldowns, ensure_ascii=False) + "\n")
        log.warning("claude 계정 %s 한도 원문: %s (쿨다운 %.0f초)", name,
                    detail[:_LOG_DETAIL_CHARS], until - now)
        return until

    def _read_future(self, path: Path) -> dict[str, float]:
        """The per-account times in `path` that are still ahead."""
        now = self._clock()
        found: dict[str, float] = {}
        for name, until in read_json_mapping(path).items():
            if isinstance(until, (int, float)) and until > now:
                found[str(name)] = float(until)
        return found

    def _cooling(self) -> frozenset[str]:
        return frozenset(self._read_future(self._cooldown_path))

    def all_limited(self) -> bool:
        return self._cooling().issuperset(self.accounts)

    def earliest_reset(self) -> float | None:
        """The soonest reset any account's limit message named; None when none did."""
        resets = self._read_future(self._reset_path)
        return min((resets[name] for name in self.accounts if name in resets), default=None)

    def use(self, name: str) -> None:
        """Points the next turn at `name` and records whether we left the first account."""
        before = self.current()
        if name != before:
            self._write_account(name)
            log.info("claude 계정을 %s 에서 %s 로 바꾼다", before, name)
        if name == self.accounts[0]:
            if self._state_path.exists():
                with contextlib.suppress(OSError):
                    self._state_path.unlink()
        else:
            state = self._read_state()
            if not state:
                now = self._clock()
                state = {"away_since": now, "last_attempt_at": now}
            state["account"] = name
            self._write_state(state)

    def mark_first_failed(self) -> None:
        """The first account was tried again and was still limited."""
        state = self._read_state()
        if state:
            state["last_attempt_at"] = self._clock()
            self._write_state(state)

    def _return_due(self) -> bool:
        state = self._read_state()
        if not state:
            return False
        return (self._clock() - float(state.get("last_attempt_at", 0))) > self._interval

    def _read_state(self) -> dict[str, Any]:
        return read_json_mapping(self._state_path)

    def _write_state(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(self._state_path, json.dumps(dict(state), ensure_ascii=False) + "\n")

    def _write_account(self, name: str) -> None:
        write_text_atomic(self._account_file, name + "\n")


class _RotatingRunner(EngineRunner):
    """Runs the primary engine through the account list; other engines pass through."""

    def __init__(self, inner: EngineRunner, primary: Engine, rotation: ClaudeAccountRotation) -> None:
        # Not calling super().__init__: every other attribute is the inner runner's.
        self._inner = inner
        self._primary = primary
        self._rotation = rotation

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def turn_account(self) -> str:
        """The account a call starting now runs on; the turn pins it for the main run and its helper processes."""
        return self._rotation.candidates()[0]

    def _start_names(self, request: EngineRequest) -> tuple[str, ...]:
        """Accounts to try for `request`: from the one the turn pinned, else from today's first candidate.

        A pin that today's first candidate has moved past was found limited since the turn
        read it, so a later call of the same turn starts after it.
        """
        names = self._rotation.candidates()
        pinned = (request.engine_env.get(ACCOUNT_PIN_ENV) or "").strip()
        if pinned in names:
            start = names.index(pinned)
            return names[start:] + names[:start]
        return names

    def warm_up(self, engine: Engine, request: EngineRequest, timeout_sec: float | None = None) -> None:
        """Starts the early process only when `run` would start on the account it starts on, with the same env."""
        if engine is not self._primary:
            self._inner.warm_up(engine, request, timeout_sec)
            return
        start = self._start_names(request)[0]
        if start != self._rotation.current():
            WARM_TURNS.note_miss(request.request_id, MISS_ACCOUNT_ROTATION)
            return
        self._inner.warm_up(engine, self._strict(request, start), timeout_sec)

    @staticmethod
    def _strict(request: EngineRequest, account: str | None = None) -> EngineRequest:
        """`request` with strict account env; `account` pins this call, whatever the shared file says."""
        env = {**request.engine_env, STRICT_ACCOUNT_ENV: "1"}
        if account:
            env[ACCOUNT_PIN_ENV] = account
        return dataclasses.replace(request, engine_env=env)

    def _retry_request(self, engine: Engine, request: EngineRequest) -> EngineRequest:
        """The request for the next account: a session the limited attempt already opened is resumed.

        The CLI opens the session transcript before the API call, so a limited
        attempt leaves it behind and --session-id on the same id fails with
        "already in use". Accounts share the bot's home, so the next account
        reads that transcript.
        """
        if request.resume or not request.session_id:
            return request
        reader = ClaudeTranscriptReader(request.workdir, home=engine.spec.home_dir)
        if not reader.transcript_path(request.session_id).exists():
            return request
        return dataclasses.replace(request, resume=True)

    def run(self, engine: Engine, request: EngineRequest,
            timeout_sec: float | None = None) -> EngineResponse:
        if engine is not self._primary:
            return self._inner.run(engine, request, timeout_sec)
        rotation = self._rotation
        names = self._start_names(request)
        strict = self._strict(request)
        for index, name in enumerate(names):
            if index:
                strict = self._retry_request(engine, strict)
            rotation.use(name)
            strict = self._strict(strict, name)
            response = self._inner.run(engine, strict, timeout_sec)
            limit = engine.detect_usage_limit(response)
            if limit is None:
                return response
            rotation.mark_limited(name, limit.detail)
            if name == rotation.accounts[0]:
                rotation.mark_first_failed()
            if index + 1 < len(names):
                log.warning("claude 계정 %s 가 사용 한도에 걸려 다음 계정으로 넘어간다", name)
        # Every account reported the limit; the last response lets the engine fallback follow.
        if limit is None or not rotation.all_limited():
            return response
        return self._exhausted(response, limit)

    def _exhausted(self, response: EngineResponse, limit: UsageLimit) -> EngineResponse:
        """`response` marked as the limit of every account, naming the earliest reset when one is known."""
        reset = self._rotation.earliest_reset()
        detail = limit.detail
        body = response.body
        if reset is not None:
            when = datetime.fromtimestamp(reset, KST).strftime("%m-%d %H:%M")
            detail = f"{detail} (모든 계정 한도 소진, 가장 이른 초기화 {when} KST)"
            body = usage_limit_notice(detail)
        usage_limit = {"detail": detail, "source": limit.source, ALL_ACCOUNTS_KEY: True, RESET_KEY: reset}
        return dataclasses.replace(response, body=body, raw={**response.raw, "usage_limit": usage_limit})


def rotating_runner(runner: EngineRunner, primary: Engine, profile: Profile) -> EngineRunner:
    """`runner` itself unless the profile lists two or more accounts and the launcher gave an account file."""
    accounts = parse_accounts(profile.primary_engine.options)
    if not accounts:
        return runner
    account_file = os.environ.get("CLAUDE_ACCOUNT_FILE")
    if not account_file:
        log.warning("accounts 가 있지만 CLAUDE_ACCOUNT_FILE 이 없어 계정 전환을 끈다")
        return runner
    rotation = ClaudeAccountRotation(
        accounts, Path(account_file), profile.paths.claude_account_state,
    )
    return _RotatingRunner(runner, primary, rotation)
