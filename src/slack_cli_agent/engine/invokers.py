"""The callers' entry to an engine: one call, with or without a fallback behind it."""

from __future__ import annotations

import dataclasses
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Protocol

from ..session.manager import AUTH_FAILURE_REASON
from .base import CallOrigin, Engine, EngineRequest, EngineResponse
from .claude_limit_reset import ALL_ACCOUNTS_KEY, RESET_KEY

if TYPE_CHECKING:
    from .runner import FallbackEngine

log = logging.getLogger(__name__)


class EngineInvoker(ABC):
    """Runs one engine call. Callers don't know whether fallback is configured.

    Calling EngineRunner.run(engine, request) directly, bypassing this,
    skips FallbackEngine.run() even when fallback is configured — its
    switch decision and state recording never run, so hitting a usage
    limit never triggers a switch. Assembly decides which invoker to
    use; callers only see this contract.
    """

    @abstractmethod
    def invoke(self, request: EngineRequest,
               origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse: ...

    def warm_up(self, request: EngineRequest) -> None:  # noqa: B027
        """Starts the engine early for a request whose prompt is still being written; default: nothing."""

    def cancel_warm(self, request_id: str) -> None:  # noqa: B027
        """Ends an early start the request never claimed; default: nothing."""

    def turn_account(self) -> str | None:
        """The Claude account a call starting now runs on, when account rotation is on; default: none."""
        return None


class EngineRunPort(Protocol):
    """What DirectInvoker needs. EngineRunner satisfies it."""

    def run(self, engine: Engine, request: EngineRequest) -> EngineResponse: ...

    def warm_up(self, engine: Engine, request: EngineRequest) -> None: ...

    def cancel_warm(self, request_id: str) -> None: ...


#: The line left in the thread when a single engine's login has expired.
DIRECT_AUTH_FAILURE_REPLY = "엔진 로그인이 풀려 이 요청을 처리하지 못했습니다. 관리자에게 알렸습니다."

#: Interval that keeps a DM from going out for every request that arrives
#: while the login is expired, or while a limit names no reset time.
DIRECT_AUTH_NOTIFY_INTERVAL_SEC = 3600.0


class DirectInvoker(EngineInvoker):
    """No fallback configured — runs that one engine via the runner.

    A lapsed-login failure is made visible to people here. Without a fallback,
    FallbackEngine's auth-failure detection never runs, so codex exit code 1 stays a
    private failure and the thread gets no reply.
    """

    def __init__(self, runner: EngineRunPort, engine: Engine,
                 notify: Callable[[str], object] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._runner = runner
        self._engine = engine
        self._notify = notify
        self._clock = clock
        self._last_auth_notice = float("-inf")
        self._limit_quiet_until = float("-inf")

    def invoke(self, request: EngineRequest,
               origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
        # No fallback means no recovery probe, so origin has nothing to gate.
        response = self._runner.run(self._engine, request)
        # A success has nothing to judge, and a runner double returning
        # something that is not a response passes through unchanged.
        if not isinstance(response, EngineResponse) or response.ok:
            return response
        self._notify_exhausted_accounts(response)
        note = self._engine.detect_auth_failure(response)
        if note is None:
            return response
        self._notify_auth_failure(note)
        # auth_failure is in NO_RETRY_REASONS, so the new-session retry does
        # not burn the same credential once more.
        return dataclasses.replace(
            response, body=DIRECT_AUTH_FAILURE_REPLY, user_facing=True,
            failure_reason=AUTH_FAILURE_REASON,
        )

    def warm_up(self, request: EngineRequest) -> None:
        warm_up = getattr(self._runner, "warm_up", None)
        if warm_up is not None:
            warm_up(self._engine, request)

    def cancel_warm(self, request_id: str) -> None:
        cancel = getattr(self._runner, "cancel_warm", None)
        if cancel is not None:
            cancel(request_id)

    def turn_account(self) -> str | None:
        turn_account = getattr(self._runner, "turn_account", None)
        return turn_account() if turn_account is not None else None

    def _notify_exhausted_accounts(self, response: EngineResponse) -> None:
        """One notice per outage: silent until the reset it named, or for an hour when none was named."""
        limit = response.raw.get("usage_limit")
        if self._notify is None or not isinstance(limit, Mapping) or not limit.get(ALL_ACCOUNTS_KEY):
            return
        now = self._clock()
        if now < self._limit_quiet_until:
            return
        self._limit_quiet_until = limit.get(RESET_KEY) or now + DIRECT_AUTH_NOTIFY_INTERVAL_SEC
        self._send(f"*{self._engine.name} 계정이 모두 사용 한도에 걸렸습니다*\n\n- {limit.get('detail', '')}")

    def _notify_auth_failure(self, note: str) -> None:
        if self._notify is None:
            return
        now = self._clock()
        if now - self._last_auth_notice < DIRECT_AUTH_NOTIFY_INTERVAL_SEC:
            return
        self._last_auth_notice = now
        self._send(f"*{self._engine.name} 로그인이 풀렸습니다*\n\n- {note}")

    def _send(self, body: str) -> None:
        if self._notify is None:
            return
        try:
            self._notify(body)
        except Exception:  # a failed notice must not end the request
            log.exception("소유자 알림에 실패했다")


class FallbackInvoker(EngineInvoker):
    """Fallback configured — delegates to FallbackEngine.run(), which includes the switch decision."""

    def __init__(self, engine: FallbackEngine) -> None:
        self._engine = engine

    def invoke(self, request: EngineRequest,
               origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
        return self._engine.run(request, origin)

    def warm_up(self, request: EngineRequest) -> None:
        self._engine.warm_up(request)

    def cancel_warm(self, request_id: str) -> None:
        self._engine.runner.cancel_warm(request_id)

    def turn_account(self) -> str | None:
        turn_account = getattr(self._engine.runner, "turn_account", None)
        return turn_account() if turn_account is not None else None
