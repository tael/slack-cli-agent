"""One claude process driven by a ClaudeSDKClient.

Imported only when an SDK turn runs: importing claude-agent-sdk is slow. The
process is started and supervised by StreamJsonRun instead of the SDK's own
transport, which inherits os.environ and starts no process group. So the
environment, the deadline, the group kill and the cancel registration are the
ones every other engine turn has.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import json
import logging
import os
import subprocess
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, CLIConnectionError
from claude_agent_sdk._errors import MessageParseError
from claude_agent_sdk._internal.transport import Transport

from .claude_sdk import Launch
from .signal_ledger import SOURCE_CANCELLED
from .stream import StreamedProcess
from .stream_json import StreamJsonRun

log = logging.getLogger(__name__)

CONTROL_PREFIX = "control_"

# The SDK gives up on a slow start after 60 seconds by default, and a retry only adds load to a busy machine.
# It reads this from os.environ alone. Longer than any turn, so the process deadline decides.
os.environ.setdefault("CLAUDE_CODE_STREAM_CLOSE_TIMEOUT", str(24 * 60 * 60 * 1000))


def _message_of(line: str) -> dict[str, Any] | None:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return None
    return message if isinstance(message, dict) else None


def _is_control(message: dict[str, Any] | None) -> bool:
    return message is not None and str(message.get("type", "")).startswith(CONTROL_PREFIX)


def without_control_lines(stdout: str) -> str:
    """The turn's events alone, as an engine without the SDK handshake prints them."""
    return "".join(
        line for line in io.StringIO(stdout, newline="\n")
        if f'"{CONTROL_PREFIX}' not in line or not _is_control(_message_of(line))
    )


class SdkRun(Transport):
    """A started process and the SDK session on it; the caller's side has StreamJsonRun's call shape.

    The session lives on an event loop in a thread of its own, so the process
    can connect while the caller still builds the prompt.
    """

    def __init__(self, launch: Launch, on_stdout_line: Callable[[str], None] | None = None) -> None:
        self._on_stdout_line = on_stdout_line
        self._loop = asyncio.new_event_loop()
        self._incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._prompt: asyncio.Queue[str | None] = asyncio.Queue()
        self._delivered: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._answered = False
        self.ended = threading.Event()
        started = False
        try:
            self._run = StreamJsonRun(
                launch.cmd, launch.cwd, launch.timeout, launch.env, launch.settled, self._feed, stdin_input=True,
            )
            started = True
        finally:
            if not started:
                self._loop.close()
        threading.Thread(target=self._watch_end, daemon=True, name="sdk-output-end").start()
        threading.Thread(target=self._serve, daemon=True, name="sdk-session").start()

    @property
    def pid(self) -> int:
        return self._run.pid

    def alive(self) -> bool:
        return self._run.alive()

    def send_prompt(self, prompt: str) -> None:
        """Waits for the connection, then hands the prompt over; OSError when either fails."""
        self._post(self._prompt, prompt)
        failure = self._delivered.exception()
        if failure is not None:
            raise OSError(f"SDK 세션에 프롬프트를 전달하지 못했다 : {failure}") from failure

    def result(
        self, silence_limit: float | None = None, on_silent: Callable[[float], None] | None = None,
    ) -> StreamedProcess:
        try:
            done = self._run.result(silence_limit, on_silent)
        except subprocess.TimeoutExpired as expired:
            if isinstance(expired.output, str):
                expired.output = without_control_lines(expired.output)
            raise
        done.stdout = without_control_lines(done.stdout)
        return done

    def cancel(self, source: str = SOURCE_CANCELLED) -> None:
        self._run.cancel(source)

    def _post(self, queue: asyncio.Queue[Any], item: Any) -> None:
        # The loop is gone once the session ended; later lines only matter to the run that collects them.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(queue.put_nowait, item)

    def _feed(self, line: str) -> None:
        message = _message_of(line)
        if message is not None:
            self._post(self._incoming, message)
        if self._on_stdout_line is not None and not _is_control(message):
            # Last: whatever it raises is dropped by the caller, StreamJsonRun's reader.
            self._on_stdout_line(line)

    def _watch_end(self) -> None:
        self._run.wait_output_end()
        self.ended.set()
        self._post(self._incoming, None)
        self._post(self._prompt, None)

    def _serve(self) -> None:
        with asyncio.Runner(loop_factory=lambda: self._loop) as runner:
            failure = runner.run(self._outcome())
        if not self._delivered.done():
            self._delivered.set_exception(failure or CLIConnectionError("프롬프트 전달 전에 세션이 끝났다"))
        elif failure is not None:
            log.warning("SDK 세션 읽기가 중단됐다. 응답은 원본 출력에서 읽는다", exc_info=failure)

    async def _outcome(self) -> BaseException | None:
        """What ended the session early, handed to send_prompt; the run collects the raw output either way."""
        (ended,) = await asyncio.gather(self._session(), return_exceptions=True)
        return ended

    async def _session(self) -> None:
        client = ClaudeSDKClient(ClaudeAgentOptions(), transport=self)
        await client.connect()
        try:
            prompt = await self._prompt.get()
            if prompt is None:
                return
            await client.query(prompt)
            self._delivered.set_result(None)
            async for _message in client.receive_messages():
                pass
        except MessageParseError:
            # The engine parses the raw lines, so an event the SDK cannot type ends only its reading.
            log.warning("claude-agent-sdk 가 이벤트 하나를 해석하지 못해 읽기를 멈춘다", exc_info=True)
        finally:
            await client.disconnect()

    async def connect(self) -> None:
        """The process already runs."""

    async def write(self, data: str) -> None:
        message = _message_of(data)
        if message is not None and message.get("type") == "user":
            self._run.send(data)
        else:
            self._run.write_line(data)

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (message := await self._incoming.get()) is not None:
            self._answered = self._answered or _is_control(message)
            yield message
        if not self._answered:
            # Raised so that the pending initialize fails now instead of at its own time limit.
            raise CLIConnectionError("엔진 프로세스가 연결 응답 전에 끝났다")

    async def close(self) -> None:
        """The process is ended by its closed input, its deadline or the cancel registration, not here."""

    def is_ready(self) -> bool:
        return not self.ended.is_set()

    async def end_input(self) -> None:
        """StreamJsonRun closes the input at the final result."""


def run_turn(
    launch: Launch, prompt: str, on_stdout_line: Callable[[str], None] | None = None,
) -> StreamedProcess:
    """One process per turn."""
    return finish_turn(SdkRun(launch, on_stdout_line), prompt)


def finish_turn(run: SdkRun, prompt: str) -> StreamedProcess:
    """Hands the prompt over and collects. A process that ended before taking it is returned with its exit code."""
    delivered = False
    try:
        run.send_prompt(prompt)
        delivered = True
    except OSError as exc:
        log.warning("%s : pid=%d", exc, run.pid)
    finally:
        if not delivered and not run.ended.is_set():
            run.cancel()
    return run.result()
