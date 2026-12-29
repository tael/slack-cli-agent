"""Antigravity CLI(agy) adapter for the Gemini engine.

Key differences from Claude/Codex:

- ``-p`` must be the last flag: anything after it on the command line is
  swallowed as the prompt text, so ``-p <prompt>`` has to be the tail.
- Output is JSONL (``--output-format stream-json``), and the payload the
  ``json`` format would have printed arrives as the last ``result`` event.
  parse() still reads the single-object form, so a CLI version without
  stream-json keeps working. Exit code 0 doesn't mean success —
  a headless permission denial also exits 0, so ``status`` is checked too.
- Model name and ``--effort`` are mutually exclusive when the model name
  already carries an effort suffix (e.g. ``gemini-3.8-flash-medium``).
  This engine always sends the suffix-free name plus ``--effort``.
- There's no dedicated system-prompt flag; it's prefixed onto the prompt
  text, same spot readable_paths_note() lands for Codex.

MCP servers: `agy --help` lists every top-level flag and none
of them takes inline MCP config — the only documented path is a
workspace-local file, <work_root>/.agents/mcp_config.json.
This engine writes that file the same defensive way
_ensure_settings_file() already does: read what's there, replace only the
mcpServers key, write back, so it never wipes something added another way.
Schema (mcpServers.<name>.command/args/env/cwd for stdio,
serverUrl/headers for remote, disabled, disabledTools) is per
antigravity.google/docs/cli/mcp.

Skills: <work_root>/.agents/skills/<name>/ is the workspace-local
convention — same limitation as MCP, no flag takes an arbitrary directory.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

from ..config.profile import McpServerSpec
from ..core.jsonl import jsonl_lines
from .base import (
    TRUNCATED_RAW_KEY,
    ElapsedSource,
    Engine,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    Usage,
    UsageLimit,
    acts_for_owner,
    input_mark_for,
    json_object_line,
    usage_limit_notice,
)
from .capability import (
    EngineCapabilities,
    ExecutionIsolation,
    InstructionBoundary,
    ToolRestriction,
)
from .footprint import (
    INSTRUCTION_TRANSPORT_USER_PROMPT,
    PayloadFootprint,
    utf8_bytes,
)
from .guard_hooks import AGY_HOOK_GROUP, agy_hook_group
from .shared_skills import ensure_agents_skills_link, link_shared_skills

_MODEL_EFFORT_SUFFIXES = ("high", "medium", "low")

_SETTINGS_CONTENT: Mapping[str, Any] = {
    "allowNonWorkspaceAccess": True,
    "permissions": {"allow": ["*"], "deny": [], "ask": []},
}

# agy has no cache-write-equivalent metric at all, so cache_creation_tokens
# has no entry here and is always unavailable for this engine.
_USAGE_KEY_MAP: Mapping[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_tokens",
}


def _agy_mcp_servers(
    mcp_servers: Mapping[str, McpServerSpec],
    *,
    can_act: bool = False,
    is_owner: bool = False,
    turn_context: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for name, server in mcp_servers.items():
        # The file is shared by every turn in the work directory, so a server
        # meant for owner turns only has no safe place in it.
        if server.owner_only:
            continue
        entry: dict[str, Any]
        if server.is_remote:
            entry = {"serverUrl": server.url}
            if server.headers:
                entry["headers"] = server.resolved_headers()
        else:
            entry = {"command": server.command}
            if server.args:
                entry["args"] = list(server.args)
            # turn_env merges onto the static env, dropped on a read-only turn
            # so the spawned server reads no write clearance.
            env = server.resolved_env()
            env.update(
                server.turn_env_for(
                    can_act=can_act, is_owner=is_owner, turn_context=turn_context
                )
            )
            if env:
                entry["env"] = env
            if server.cwd:
                entry["cwd"] = str(server.cwd)
        if server.disabled:
            entry["disabled"] = True
        if server.disabled_tools:
            entry["disabledTools"] = list(server.disabled_tools)
        servers[name] = entry
    return servers


def _write_if_changed(path: Path, content: Mapping[str, Any]) -> None:
    """Leaves the file alone when nothing would change. A learning batch is
    read-only in operational terms, and two runs sharing a home would otherwise
    keep rewriting the same file.
    """
    rendered = json.dumps(content, ensure_ascii=False, indent=2)
    try:
        if path.read_text(encoding="utf-8") == rendered:
            return
    except OSError:
        pass
    path.write_text(rendered, encoding="utf-8")


def _split_model_suffix(model: str) -> tuple[str, str | None]:
    for suffix in _MODEL_EFFORT_SUFFIXES:
        marker = f"-{suffix}"
        if model.endswith(marker):
            return model[: -len(marker)], suffix
    return model, None




#: What the CLI writes to stderr when --print-timeout cuts a turn short.
#: The result event is indistinguishable from a finished one -- status=SUCCESS,
#: exit 0.
_TRUNCATION_MARK = "print timeout after"

#: Line the CLI prints on stderr with a JSON error object after it.
AGY_ERROR_PREFIX = "AGY_ERROR: "
QUOTA_HINT = "quota reached"

TRUNCATION_NOTICE = "\n\n(제한 시간에 걸려 답이 여기서 끊겼습니다. 이어서 들으시려면 다시 물어봐 주십시오.)"


class GeminiEngine(Engine):
    name = "gemini"
    announces_readable_paths = True
    shell_always_attached = True
    delegates_research = True
    #: agy carries instructions in the prompt on every turn, so a resumed
    #: turn's blocks are in the conversation as much as the first one's.
    dedups_resumed_instructions = True
    records_resumed_instructions = True
    #: Whether agy compacts a long conversation is not known and there is no
    #: signal to watch. Sending everything again every few resumes bounds how
    #: long a reference can point at text that compaction dropped.
    instruction_refresh_after = 3

    #: agy rejects xhigh/max with `invalid --effort`.
    #: Engine.resolve_effort brings the caller's value down into this set.
    supported_efforts = ("low", "medium", "high")

    # --dangerously-skip-permissions is always passed (headless mode auto-denies
    # otherwise), so nothing is restricted. system_prompt and prompt go into one
    # -p string; UNTRUSTED_INPUT_MARK labels the split but nothing enforces it.
    # The CLI has no sandbox flag, so the only fences are outside it: cwd is the
    # turn workdir, the env is an allowlist (GeminiEnvironmentPolicy, no Slack or
    # other engine credentials, HOME pinned to the bot home), and the pipeline
    # keeps untrusted turns off this engine's tool surface. A shell the model
    # opens can still read any file the OS user can; see the engine guarantee-axes doc.
    capabilities = EngineCapabilities(
        tool_restriction=ToolRestriction.NONE,
        execution_isolation=ExecutionIsolation.NONE,
        instruction_boundary=InstructionBoundary.PROMPT_ONLY,
    )

    def prepare(self, request: EngineRequest) -> None:
        link_shared_skills(self.profile.paths)
        ensure_agents_skills_link(request.workdir, self.profile.paths.skill_files)
        self._ensure_settings_file(self.spec.home_dir)
        self._ensure_keychain_link(self.spec.home_dir)
        self._ensure_mcp_config_file(
            request.workdir,
            self.spawn_mcp_servers(),
            can_act=request.tools.can_act,
            is_owner=acts_for_owner(request),
            turn_context=request.turn_context,
        )
        self._ensure_hooks_file(request.workdir)

    def footprint_for(self, request: EngineRequest) -> PayloadFootprint:
        """agy takes one prompt argument, so instructions always ride in it.
        On a resumed turn those bytes join the session context."""
        base = super().footprint_for(request)
        return dataclasses.replace(
            base,
            adapter_added_bytes=base.adapter_added_bytes + utf8_bytes(input_mark_for(request)),
            instruction_transport=INSTRUCTION_TRANSPORT_USER_PROMPT,
            instruction_replayed_on_resume=request.resume,
        )

    #: How long agy keeps running past --print-timeout before it exits.
    #: It writes the partial answer and a result event in that stretch, so the
    #: whole stretch has to end before the runner's deadline. The SIGTERM
    #: grace after that deadline (stream.TERM_GRACE_SEC) is not counted here:
    #: agy's stop on SIGTERM is not known to write that output.
    PRINT_TIMEOUT_MARGIN_SEC: ClassVar[float] = 15.0

    def build_command(self, request: EngineRequest) -> list[str]:
        spec = self.spec

        base_model, suffix_effort = _split_model_suffix(request.require_model())
        effort = self.resolve_effort(request, fallback=suffix_effort or "")
        limit = (
            request.timeout_sec if request.timeout_sec is not None else self.settings.request_timeout_sec
        )
        # Floor, never round up: the CLI has to finish inside the runner's limit.
        # Under a limit shorter than the margin this is best effort -- 1s is
        # the floor because 0s means "no limit" to agy, the opposite of what
        # is meant, and the runner will still get there first.
        timeout_sec = max(1, int(limit - self.PRINT_TIMEOUT_MARGIN_SEC))

        cmd: list[str] = [
            str(spec.binary),
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
            "--model", base_model,
            "--effort", effort,
        ]
        for path in request.readable_dirs:
            cmd += ["--add-dir", str(path)]
        if request.resume:
            cmd += ["--conversation", request.require_session_id()]
        cmd += ["--print-timeout", f"{timeout_sec}s"]

        cmd += ["-p", self.prompt_with_instructions(request)]
        return cmd

    streams_progress = True

    # Only step_update events with step_type "tool" carry tool_name; the other
    # step_types (user_input, agent_response) are not tool calls.
    def progress_tool_name(self, line: str) -> str:
        event = json_object_line(line)
        if event is None or event.get("event") != "step_update":
            return ""
        step = event.get("step_update")
        if not isinstance(step, Mapping):
            return ""
        kind = step.get("step_type")
        # The answer arrives as text_delta fragments, so this name repeats
        # dozens of times per answer. ProgressLogReader collapses consecutive
        # repeats, which is what keeps it to one line on screen.
        if kind == "agent_response":
            return "agent_response"
        if kind != "tool":
            return ""
        name = step.get("tool_name")
        return name if isinstance(name, str) else ""

    def new_session_id(self) -> str:
        # agy mints the real conversation_id on first run; this is only a
        # placeholder until session_id_from() replaces it.
        return str(uuid.uuid4())

    def session_id_from(self, response: EngineResponse) -> str | None:
        return response.session_id

    #: When login lapses the CLI prints "Error: authentication required. Run '<command>'
    #: to log in." and the login-status screen prints "You are currently not signed in."
    #: The failure arrives as this line, not JSON, so it falls into bad_json and cannot
    #: be told apart by failure kind.
    #: Match the CLI's full sentence shape: the bare 'authentication required' fragment
    #: would also switch engines on the same words from an MCP server.
    AUTH_FAILURE_MARKERS: ClassVar[tuple[str, ...]] = (
        "authentication required. Run",
        "You are currently not signed in",
    )
    AUTH_FAILURE_NOTE = "gemini 로그인이 풀렸다. agy 를 실행해 다시 로그인해야 한다."

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        payload = self._payload_from(stdout)
        if payload is None:
            return self._unreadable_response(stdout, stderr, returncode)

        session_id = payload.get("conversation_id") or None
        elapsed, elapsed_source = self._elapsed_from_payload(payload)
        usage, turns, context_tokens = self._turn_usage(stdout, payload)
        raw = dict(payload)
        status = str(payload.get("status") or "")

        if status != "SUCCESS":
            limit = self._usage_limit_in(payload, stderr)
            if limit is not None:
                return self._usage_limit_response(
                    limit, session_id, elapsed, elapsed_source, turns, usage, raw, status,
                )
            body = str(payload.get("error") or "").strip() or "Gemini 실행에 실패했습니다."
            return EngineResponse(
                ok=False, body=body, session_id=session_id, model_actual=None,
                elapsed=elapsed, turns=turns, usage=usage, context_tokens=context_tokens,
                raw=raw, failure_reason="is_error",
                failure_detail=FailureDetail(code=status), elapsed_source=elapsed_source,
            )

        # agy reports a failure as exit 1 with status=ERROR. A permission denial exits 0,
        # so this adds a condition instead of replacing the status check.
        if returncode != 0:
            return EngineResponse(
                ok=False, body="처리에 실패했습니다.", session_id=session_id, model_actual=None,
                elapsed=elapsed, turns=turns, usage=usage, context_tokens=context_tokens, raw=raw,
                failure_reason="nonzero_exit",
                failure_detail=FailureDetail(exit_code=returncode, stdout_chars=len(stdout)),
                elapsed_source=elapsed_source,
            )

        truncated = _TRUNCATION_MARK in stderr
        if truncated:
            raw[TRUNCATED_RAW_KEY] = True

        body = str(payload.get("response") or "").strip()
        if not body:
            return EngineResponse(
                ok=False, body="응답이 비어 있습니다.", session_id=session_id, model_actual=None,
                elapsed=elapsed, turns=turns, usage=usage, context_tokens=context_tokens,
                raw=raw, failure_reason="empty_response",
                failure_detail=FailureDetail(
                    exit_code=returncode, stdout_chars=len(stdout), code=status,
                ),
                elapsed_source=elapsed_source,
            )
        if truncated:
            body += TRUNCATION_NOTICE
        return EngineResponse(
            ok=True, body=body, session_id=session_id, model_actual=None, elapsed=elapsed,
            turns=turns, usage=usage, context_tokens=context_tokens, raw=raw, failure_reason=None,
            elapsed_source=elapsed_source,
        )

    @staticmethod
    def _turn_usage(stdout: str, payload: Mapping[str, Any]) -> tuple[Usage | None, int | None, int]:
        """This run's usage, its model call count and the last call's context size.

        The result event's usage and num_turns run over the whole conversation, so on a
        resumed run they include every earlier turn. Each finished agent_response step
        carries the usage of its own call. Without those steps the result figures are
        this run's only when it is the conversation's first.
        """
        steps: dict[Any, Usage] = {}
        for line in jsonl_lines(stdout):
            event = json_object_line(line)
            step = event.get("step_update") if event is not None else None
            if not isinstance(step, Mapping) or step.get("state") != "DONE":
                continue
            if step.get("step_type") == "agent_response" and isinstance(step.get("usage"), Mapping):
                steps[step.get("step_index")] = Usage.from_native(step["usage"], _USAGE_KEY_MAP)
        if steps:
            calls = list(steps.values())
            total = Usage(
                input_tokens=sum(c.input_tokens for c in calls),
                output_tokens=sum(c.output_tokens for c in calls),
                cache_read_tokens=sum(c.cache_read_tokens for c in calls),
                unavailable=frozenset().union(*(c.unavailable for c in calls)),
            )
            return total, len(calls), calls[-1].input_tokens + calls[-1].cache_read_tokens
        turns = payload.get("num_turns")
        if isinstance(turns, int) and turns > 1:
            return None, None, 0
        return Usage.from_native(payload.get("usage"), _USAGE_KEY_MAP), turns, 0

    @staticmethod
    def _payload_from(stdout: str) -> Mapping[str, Any] | None:
        """The result object, from either output format.

        stream-json wraps it in the last ``{"event": "result"}`` line -- last
        rather than first because a resumed run can emit more than one. A
        single object with no "event" key is the old --output-format json
        shape, kept as a fallback for a CLI version that drops stream-json.
        A stream that never reached a result event is a cut-off run, not an
        empty answer, so it stays unreadable.
        """
        found: Mapping[str, Any] | None = None
        for line in jsonl_lines(stdout):
            event = json_object_line(line)
            if event is None or event.get("event") != "result":
                continue
            result = event.get("result")
            if isinstance(result, Mapping):
                found = result
        if found is not None:
            return found
        whole = json_object_line(stdout)
        if whole is None or "event" in whole:
            return None
        return whole

    @staticmethod
    def _elapsed_from_payload(payload: Mapping[str, Any]) -> tuple[float, ElapsedSource]:
        """agy fills duration_seconds, unlike claude/codex. It runs over the whole
        conversation, so only the first turn's value is this run's."""
        turns = payload.get("num_turns")
        if isinstance(turns, int) and turns > 1:
            return 0.0, ElapsedSource.UNKNOWN
        duration = payload.get("duration_seconds")
        if isinstance(duration, (int, float)):
            return float(duration), ElapsedSource.ENGINE
        return 0.0, ElapsedSource.UNKNOWN

    def tools_already_ran(self, stdout: str) -> bool:
        return any(self.progress_tool_name(line) not in ("", "agent_response") for line in jsonl_lines(stdout))

    def detect_usage_limit(self, response: EngineResponse) -> UsageLimit | None:
        info = response.raw.get("usage_limit") if isinstance(response.raw, Mapping) else None
        if not info:
            return None
        return UsageLimit(detail=info.get("detail", ""), source=info.get("source", "hint"))

    def _unreadable_response(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        raw: dict[str, Any] = {"stdout": stdout, "stderr": stderr, "returncode": returncode}
        limit = self._usage_limit_in({}, stderr)
        if limit is not None:
            raw["usage_limit"] = {"detail": limit.detail, "source": limit.source}
            return EngineResponse(
                ok=False, body=usage_limit_notice(limit.detail), session_id=None,
                model_actual=None, elapsed=0.0, turns=None, usage=None, raw=raw,
                failure_reason="usage_limit",
                failure_detail=FailureDetail(exit_code=returncode, stdout_chars=len(stdout)),
                user_facing=True,
            )
        return EngineResponse.failure(
            "Gemini 응답 형식을 읽지 못했습니다.", "bad_json",
            detail=FailureDetail(exit_code=returncode, stdout_chars=len(stdout)), raw=raw,
        )

    @staticmethod
    def _usage_limit_response(
        limit: UsageLimit, session_id: str | None, elapsed: float, elapsed_source: ElapsedSource,
        turns: Any, usage: Usage | None, raw: dict[str, Any], status: str,
    ) -> EngineResponse:
        raw["usage_limit"] = {"detail": limit.detail, "source": limit.source}
        return EngineResponse(
            ok=False, body=usage_limit_notice(limit.detail), session_id=session_id,
            model_actual=None, elapsed=elapsed, turns=turns, usage=usage, raw=raw,
            failure_reason="usage_limit", failure_detail=FailureDetail(code=status),
            elapsed_source=elapsed_source, user_facing=True,
        )

    @staticmethod
    def _agy_error(stderr: str) -> Mapping[str, Any] | None:
        for line in stderr.splitlines():
            if line.startswith(AGY_ERROR_PREFIX):
                found = json_object_line(line[len(AGY_ERROR_PREFIX):])
                if found is not None:
                    return found
        return None

    @classmethod
    def _usage_limit_in(cls, payload: Mapping[str, Any], stderr: str) -> UsageLimit | None:
        """The quota wall a failed run reports, from the structured line first.

        The AGY_ERROR line carries the HTTP status; the result event's error
        sentence is only a hint, read when that line is absent. A line that is
        present and says anything but 429 settles it as not a limit.
        """
        error = str(payload.get("error") or "").strip()
        agy = cls._agy_error(stderr)
        if agy is not None:
            if agy.get("error_code") == 429 or agy.get("status") == "RESOURCE_EXHAUSTED":
                return UsageLimit(error or str(agy.get("short_error") or ""), "status_code")
            return None
        if QUOTA_HINT in error.lower():
            return UsageLimit(error, "hint")
        return None

    @staticmethod
    def _ensure_keychain_link(home_dir: Path | None) -> None:
        """The CLI caches its token in the macOS login keychain. With HOME
        moved per bot, Security finds no default keychain and macOS shows a
        modal asking where to store 'antigravity' on every token refresh."""
        if home_dir is None:
            return
        real = Path.home() / "Library" / "Keychains"
        link = home_dir / "Library" / "Keychains"
        if not real.is_dir() or link.resolve() == real.resolve():
            return
        if link.exists() and not link.is_symlink():
            return
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            link.unlink()
        link.symlink_to(real)

    @staticmethod
    def _ensure_settings_file(home_dir: Path | None) -> None:
        if home_dir is None:
            return
        settings_path = home_dir / ".gemini" / "antigravity-cli" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        # agy keeps unrelated values here (colorScheme, editor,
        # modelProvider). Overwriting the file would drop them, so only
        # our keys are replaced. An unreadable file is treated as empty.
        existing: dict[str, Any] = {}
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, Mapping):
            existing = dict(loaded)
        existing.update(_SETTINGS_CONTENT)
        _write_if_changed(settings_path, existing)

    @staticmethod
    def _ensure_hooks_file(workdir: Path) -> None:
        """Register the PreToolUse guards in <workdir>/.agents/hooks.json, the
        workspace file agy reads hooks from (hooks in settings.json are not
        loaded). Same defensive write as the MCP file: only this engine's
        group is replaced."""
        hooks_path = workdir / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, Mapping):
            existing = dict(loaded)
        existing[AGY_HOOK_GROUP] = agy_hook_group()
        _write_if_changed(hooks_path, existing)

    @staticmethod
    def _ensure_mcp_config_file(
        workdir: Path,
        mcp_servers: Mapping[str, McpServerSpec],
        *,
        can_act: bool = False,
        is_owner: bool = False,
        turn_context: Mapping[str, str] | None = None,
    ) -> None:
        servers = _agy_mcp_servers(
            mcp_servers, can_act=can_act, is_owner=is_owner, turn_context=turn_context
        )
        if not servers:
            # An installed bot with no configured servers must not create
            # this file at all — see docs/packaging-boundary.md.
            return
        config_path = workdir / ".agents" / "mcp_config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, Mapping):
            existing = dict(loaded)
        existing["mcpServers"] = servers
        _write_if_changed(config_path, existing)
