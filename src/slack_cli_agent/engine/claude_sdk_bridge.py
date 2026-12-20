"""Carries one claude process's stream-json events through claude-agent-sdk.

Imported only when an SDK turn runs: it needs the optional `sdk` extra. The
process is started and supervised by StreamJsonRun, so the deadline, the
process-group kill and the cancel registration are the ones every other engine
turn has. The SDK transport only hands the raw lines to the SDK's reader.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk._errors import MessageParseError
from claude_agent_sdk._internal.transport import Transport

from .claude_sdk import Launch
from .stream import StreamedProcess
from .stream_json import StreamJsonRun

log = logging.getLogger(__name__)


class ProcessLineTransport(Transport):
    """Feeds the SDK the stdout lines of a process this transport starts with the argv and env it was given.

    The prompt is already in the argv and the process takes no stdin, so the
    SDK's own writes are not forwarded. Its initialize request is answered
    here with an empty success, which is all the SDK waits for.
    """

    def __init__(self, launch: Launch, on_stdout_line: Callable[[str], None] | None) -> None:
        self._launch = launch
        self._on_stdout_line = on_stdout_line
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.run: StreamJsonRun | None = None

    async def connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        launch = self._launch
        self.run = StreamJsonRun(launch.cmd, launch.cwd, launch.timeout, launch.env, launch.settled, self._feed)
        threading.Thread(target=self._signal_end, args=(self.run,), daemon=True, name="sdk-output-end").start()

    def _feed(self, line: str) -> None:
        if self._on_stdout_line is not None:
            self._on_stdout_line(line)
        self._post(line)

    def _signal_end(self, run: StreamJsonRun) -> None:
        run.wait_output_end()
        self._post(None)

    def _post(self, item: str | None) -> None:
        loop = self._loop
        if loop is not None:
            # The loop is gone once the turn was collected; later lines only matter to the reaper.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._queue.put_nowait, item)

    async def write(self, data: str) -> None:
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            return
        if isinstance(message, dict) and message.get("type") == "control_request":
            self._queue.put_nowait(json.dumps({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": message.get("request_id"), "response": {}},
            }))

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            line = await self._queue.get()
            if line is None:
                return
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                yield message

    async def close(self) -> None:
        """The process is ended by its own deadline, the cancel registration or its exit, not here."""

    def is_ready(self) -> bool:
        return self.run is not None

    async def end_input(self) -> None:
        """The process has no stdin to close."""


async def _drive(transport: ProcessLineTransport) -> None:
    client = ClaudeSDKClient(ClaudeAgentOptions(), transport=transport)
    await client.connect()
    try:
        async for _message in client.receive_response():
            pass
    except MessageParseError:
        # The raw lines are collected by the run whatever the SDK makes of them,
        # and the engine parses those; an event the SDK cannot type ends only its reading.
        log.warning("claude-agent-sdk 가 이벤트 하나를 해석하지 못해 읽기를 멈춘다", exc_info=True)
    finally:
        await client.disconnect()


def run_turn(launch: Launch, on_stdout_line: Callable[[str], None] | None = None) -> StreamedProcess:
    """One process per turn: connect, read events to the result, disconnect, then collect the run."""
    transport = ProcessLineTransport(launch, on_stdout_line)
    finished = False
    try:
        asyncio.run(_drive(transport))
        finished = True
    finally:
        if not finished and transport.run is not None:
            transport.run.cancel()
    if transport.run is None:
        raise RuntimeError("SDK turn ended without starting the engine process")
    return transport.run.result()
