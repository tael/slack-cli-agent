"""Codex CLI adapter.

Three differences from Claude:

- System prompt: Codex only accepts developer_instructions when
  opening a thread. A new value on a resumed turn is ignored — the
  first value wins. So the system prompt is
  only sent on the first turn, and a resumed turn carries this turn's
  value inside the prompt string instead (_resume_prompt).
- Session: the Codex CLI mints its own thread_id, returned by
  session_id_from(). new_session_id() only produces a placeholder used
  until then.
- Prompt: passed after a ``--`` separator. Without it a prompt starting
  with a hyphen is parsed as a flag and the CLI exits with code 2.
  The official reference documents ``-`` plus
  stdin for this case but is silent on ``--``; ``--`` was confirmed to
  work against the real CLI.
- Paths: there's no --add-dir equivalent. readable_paths_note() builds
  a sentence appended to the system instructions instead.

MCP servers: codex has no --mcp-config-style flag, but `-c`
takes a dotted config path per `codex --help` ("Use a dotted path
(foo.bar.baz) to override nested values"), and learn.chatgpt.com's
config reference documents config.toml's mcp_servers.<id> keys —
command/args/env/cwd for stdio, url plus http_headers for remote,
disabled_tools, and enabled (our disabled, inverted). Each field
becomes its own -c
override, so no config.toml file needs writing for this. Secrets are the
exception: they go through env_http_headers and env_vars so the command line
carries only env var names. Skills have no
equivalent injection point: codex only scans .agents/skills
relative to CWD/repo root, or $HOME/.agents/skills — there's no flag to
point it at an arbitrary bot-owned directory.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any, ClassVar

from ..auth.tools import SKILL_TOOL
from ..config.profile import EngineSpec, McpServerSpec
from ..core.errors import ConfigError
from ..core.jsonl import jsonl_lines
from ..prompt.cache_boundary import strip_cache_boundary
from .base import (
    Engine,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    Usage,
    UsageLimit,
    acts_for_owner,
    input_mark_for,
    json_object_line,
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
from .guard_hooks import codex_hook_args
from .shared_skills import ensure_agents_skills_link, link_shared_skills
from .tool_selection import ToolAccess, ToolSelection

# Codex doesn't use Claude's cache_read_input_tokens/
# cache_creation_input_tokens names at all.
# Public because engine/transcript.py's CodexTranscriptReader reads the same
# key names out of a different event type and must not drift from this mapping.
CODEX_USAGE_KEY_MAP: Mapping[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cached_input_tokens",
    "cache_creation_tokens": "cache_write_input_tokens",
}


def _is_skill_grant(name: str) -> bool:
    """Skill or Skill(<name>). codex has no Skill tool: the grant opens nothing
    and closes nothing, so it must not decide whether the turn may write."""
    return name == SKILL_TOOL or (name.startswith(f"{SKILL_TOOL}(") and name.endswith(")"))


def _codex_reads_only(tools: ToolSelection) -> bool:
    """An allowlist whose non-skill entries are all read tools.

    always_skills puts Skill(<name>) on every turn, a non-owner's included.
    Counted as a write tool, it would turn a read-only turn into
    workspace-write with network and --approve-for-me.
    """
    # A turn with no tools at all reads nothing either; left to the profile
    # sandbox it would run workspace-write with network.
    if tools.access is ToolAccess.FORBIDDEN:
        return True
    return tools.access is ToolAccess.ALLOWLIST and all(
        tools.reads(name) for name in tools.names if not _is_skill_grant(name)
    )


def _codex_can_act(tools: ToolSelection) -> bool:
    return tools.can_act and not _codex_reads_only(tools)


def _non_owner_reads_only(request: EngineRequest) -> bool:
    """A non-owner turn always runs read-only, operator_full channel included.

    codex enforces no allowlist and gets every profile MCP server, so a
    non-owner turn under workspace-write with network and --approve-for-me
    could send or delete mail, delete pods or click in the owner's browser
    whatever its tool list said. Channel extra_tools hand a bare
    Bash/Edit/Write name to every non-owner in the channel, operators list or
    not. This engine keeps it read-only on purpose and tells the model so
    (DELEGATED_READONLY_NOTE): the system prompt says a delegated turn has
    execution tools. A read-only turn cannot call MCP tools at all.
    An unrestricted selection means no tool policy is wired at all; it keeps
    the profile sandbox.
    """
    if acts_for_owner(request):
        return False
    return request.tools.access is ToolAccess.ALLOWLIST


MCP_SECRET_ENV_PREFIX = "SCA_MCP_"


def _mcp_secret_env_name(server: str, key: str) -> str:
    digest = hashlib.sha1(f"{server}\0{key}".encode()).hexdigest()[:12].upper()
    return f"{MCP_SECRET_ENV_PREFIX}{digest}"


def _codex_mcp_config(
    mcp_servers: Mapping[str, McpServerSpec],
    *,
    can_act: bool = False,
    is_owner: bool = False,
    turn_context: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """The -c overrides for this turn's MCP servers, and the env that holds their secrets.

    A secret in a -c override is visible to every process on the host through
    the command line. Remote headers go through env_http_headers and
    reference-resolved stdio env through env_vars: the config names an env
    var and the value rides only in the codex process env.
    """
    args: list[str] = []
    secret_env: dict[str, str] = {}
    forwarded: dict[str, str] = {}
    for name, server in mcp_servers.items():
        if server.owner_only and not is_owner:
            continue
        prefix = f"mcp_servers.{name}"
        if server.disabled:
            args += ["-c", f"{prefix}.enabled=false"]
            continue
        if server.is_remote:
            args += ["-c", f"{prefix}.url={CodexEngine._toml_string(server.url)}"]
            for key, value in server.resolved_headers().items():
                var = _mcp_secret_env_name(name, key)
                secret_env[var] = value
                args += ["-c", f"{prefix}.env_http_headers.{key}={CodexEngine._toml_string(var)}"]
        else:
            args += ["-c", f"{prefix}.command={CodexEngine._toml_string(server.command)}"]
            if server.args:
                args += ["-c", f"{prefix}.args={json.dumps(list(server.args))}"]
            if server.cwd:
                args += ["-c", f"{prefix}.cwd={CodexEngine._toml_string(str(server.cwd))}"]
            # env belongs to the process this engine spawns. A remote server
            # has none, so it goes in the stdio branch only.
            names: list[str] = []
            for key, value in server.resolved_env().items():
                if server.env[key] == value:
                    args += ["-c", f"{prefix}.env.{key}={CodexEngine._toml_string(value)}"]
                    continue
                if forwarded.setdefault(key, value) != value:
                    raise ConfigError(
                        f"MCP 서버 {name}: env {key} 가 다른 서버와 다른 값을 가리킨다. "
                        "codex 는 같은 이름의 환경변수를 서버별로 나눠 전달하지 못한다"
                    )
                secret_env[key] = value
                names.append(key)
            if names:
                args += ["-c", f"{prefix}.env_vars={json.dumps(names)}"]
            # Same stdio-only placement as env: a read-only turn omits the gate
            # var so the spawned server sees no write clearance.
            for key, value in server.turn_env_for(
                can_act=can_act, is_owner=is_owner, turn_context=turn_context
            ).items():
                args += ["-c", f"{prefix}.env.{key}={CodexEngine._toml_string(value)}"]
        if server.disabled_tools:
            args += ["-c", f"{prefix}.disabled_tools={json.dumps(list(server.disabled_tools))}"]
    return args, secret_env


@dataclasses.dataclass(frozen=True)
class _CodexStream:
    """What one `codex exec --json` run left on stdout."""

    thread_id: str | None
    text: str
    usage: dict[str, Any]
    tool_errors: list[str]
    malformed: bool
    tools: list[str]
    blocked: list[str]
    bypass: list[str]


#: Full access is an explicit profile opt-in (options.sandbox), never the
#: fallback: a profile that omits the key must not get an unconfined shell.
DEFAULT_SANDBOX = "workspace-write"

_SANDBOX_ISOLATION = {
    "read-only": ExecutionIsolation.READONLY_SANDBOX,
    "workspace-write": ExecutionIsolation.WORKSPACE_WRITE,
}


class CodexEngine(Engine):
    name = "codex"
    announces_readable_paths = True
    writes_generated_images = True
    default_home = ".codex"
    home_config_probe = ("config.toml", ("mcp", "list"))
    shell_always_attached = True
    #: Only the first turn's developer_instructions stay fixed in the thread,
    #: so only that turn's blocks are referenced later.
    dedups_resumed_instructions = True

    # developer_instructions is a separate field from the prompt. Isolation is
    # whatever options.sandbox says; an explicit danger-full-access turns it
    # off entirely -- hence capabilities_for below.
    capabilities = EngineCapabilities(
        tool_restriction=ToolRestriction.COARSE_SANDBOX,
        execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
        instruction_boundary=InstructionBoundary.NATIVE,
    )

    def prepare(self, request: EngineRequest) -> None:
        link_shared_skills(self.profile.paths)
        ensure_agents_skills_link(request.workdir, self.profile.paths.skill_files)

    @classmethod
    def configured_capabilities(
        cls, spec: EngineSpec, mcp_servers: Mapping[str, McpServerSpec]
    ) -> EngineCapabilities:
        # MCP servers do not move this engine's axis: codex takes no tool
        # argument at all, so its restriction comes from the sandbox alone.
        return cls._capabilities_for_sandbox(
            str(spec.options.get("sandbox", DEFAULT_SANDBOX))
        )

    @classmethod
    def _capabilities_for_sandbox(cls, sandbox: str) -> EngineCapabilities:
        isolation = _SANDBOX_ISOLATION.get(sandbox, ExecutionIsolation.NONE)
        return dataclasses.replace(
            cls.capabilities,
            execution_isolation=isolation,
            tool_restriction=(
                ToolRestriction.COARSE_SANDBOX
                if isolation is not ExecutionIsolation.NONE
                else ToolRestriction.NONE
            ),
        )

    def _sandbox_for(self, request: EngineRequest) -> str:
        """The sandbox this turn actually runs under.

        A turn whose allowlist holds only read tools comes down to read-only
        whatever the profile asks for. codex takes no tool argument, so the
        allowlist would otherwise reach it as a sentence the model may
        ignore; the sandbox is the OS refusing the write.
        """
        if _codex_reads_only(request.tools) or _non_owner_reads_only(request):
            return "read-only"
        return str(self.spec.options.get("sandbox", DEFAULT_SANDBOX))

    def capabilities_for(self, request: EngineRequest) -> EngineCapabilities:
        return dataclasses.replace(
            self._capabilities_for_sandbox(self._sandbox_for(request)),
            # A resumed turn carries this turn's instructions inside the prompt
            # string, next to the Slack input. The CLI keeps the first turn's
            # developer_instructions whatever we pass, so that layer is no
            # longer where this turn's instructions live.
            instruction_boundary=(
                InstructionBoundary.PROMPT_ONLY if request.resume
                else InstructionBoundary.NATIVE
            ),
        )

    def footprint_for(self, request: EngineRequest) -> PayloadFootprint:
        """A resumed turn carries the instructions in the prompt, so those
        bytes join the session context and are paid again every turn."""
        base = super().footprint_for(request)
        if not request.resume:
            # The ban rides on the turn prompt, not on the session-scoped
            # instructions, so it is counted separately from the path note.
            return dataclasses.replace(base, adapter_added_bytes=utf8_bytes(
                self._session_path_note(request) + self._turn_constraint_prefix(request),
            ))
        return dataclasses.replace(
            base,
            adapter_added_bytes=base.adapter_added_bytes + utf8_bytes(input_mark_for(request)),
            instruction_transport=INSTRUCTION_TRANSPORT_USER_PROMPT,
            instruction_replayed_on_resume=True,
        )

    def blocks_outbound_writes(self, request: EngineRequest) -> bool:
        if not super().blocks_outbound_writes(request):
            return False
        # sandbox_workspace_write.network_access only lifts the workspace-write
        # sandbox; read-only stays closed whatever the profile asks for.
        if self.capabilities_for(request).execution_isolation is ExecutionIsolation.WORKSPACE_WRITE:
            return not self.spec.options.get("network")
        return True

    def _mcp_config(self, request: EngineRequest, sandbox: str) -> tuple[list[str], dict[str, str]]:
        return _codex_mcp_config(
            self.spawn_mcp_servers(),
            can_act=_codex_can_act(request.tools) and sandbox != "read-only",
            is_owner=acts_for_owner(request),
            turn_context=request.turn_context,
        )

    def process_env(self, request: EngineRequest) -> dict[str, str]:
        return self._mcp_config(request, self._sandbox_for(request))[1]

    def build_command(self, request: EngineRequest) -> list[str]:
        binary = str(self.spec.binary)
        sandbox = self._sandbox_for(request)
        # codex exec hardcodes approval_policy=never in non-interactive JSON
        # mode -- no -c override changes it -- and under that policy every
        # MCP-backed tool call fails outright with "MCP tool call requires
        # approval, but approval policy is never". --approve-for-me routes
        # approval through automatic review instead, the only path that lets
        # MCP tools run headless. It always runs under workspace-write, so it
        # only substitutes when that's the sandbox this turn already wanted;
        # a read-only turn keeps the stricter path and cannot call MCP tools.
        auto_approve = sandbox == "workspace-write"
        cmd: list[str] = [binary, "exec"]
        if auto_approve:
            cmd.append("--approve-for-me")
        if request.resume:
            cmd.append("resume")
        cmd += ["--json", "--skip-git-repo-check"]
        # PreToolUse guards: claude gets them through --settings, codex only here.
        cmd += codex_hook_args()
        if self.spec.options.get("network") and sandbox == "workspace-write":
            # The key only lifts workspace-write; a read-only turn keeps it off
            # so the command shows the network closed, not just the sandbox.
            cmd += ["-c", "sandbox_workspace_write.network_access=true"]
        cmd += ["-m", request.require_model()]
        # Always sent, never omitted: leaving it out lets the CLI pick its own
        # default while the audit records the requested value.
        cmd += ["-c", f"model_reasoning_effort={self._toml_string(self.resolve_effort(request))}"]
        cmd += self._mcp_config(request, sandbox)[0]
        if not request.resume:
            instructions = strip_cache_boundary(request.system_prompt) + self._session_path_note(request)
            if instructions:
                cmd += ["-c", f"developer_instructions={self._toml_string(instructions)}"]

        if request.resume:
            # resume doesn't accept --sandbox or -C; achieve the same effect via config keys instead.
            cmd += ["-c", f"sandbox_mode={self._toml_string(sandbox)}",
                   request.require_session_id(), "--", self._resume_prompt(request)]
        else:
            # -c sandbox_mode=, not the --sandbox flag: the flag form errors
            # with "cannot be used with '--approve-for-me'" while the config
            # override doesn't, and both restrict the turn the same way.
            cmd += ["-c", f"sandbox_mode={self._toml_string(sandbox)}",
                    "-C", str(request.workdir), "--",
                    self._turn_constraint_prefix(request) + request.prompt]
        return cmd

    def _session_path_note(self, request: EngineRequest) -> str:
        """The path note rides on developer_instructions, which is the only
        place a first turn can carry it -- codex's --add-dir adds writable
        paths, not readable ones. It is written even with no system prompt:
        the review path opens its session that way and would otherwise be
        told nothing about where it may read."""
        return self.readable_paths_note(request.readable_dirs) + self.write_paths_note(request)

    def _turn_constraint_prefix(self, request: EngineRequest) -> str:
        """The tool ban on a first turn.

        It cannot go in developer_instructions: that value is fixed for the
        session, so a banned first turn would keep banning turns that allow
        tools. The mark comes with it -- without one the constraint would sit
        next to the Slack input with no boundary between them.

        Carries the allowlist wording too: codex has no tool argument, so this
        is the only place an ALLOWLIST request reaches the model.
        """
        note = (
            self.tool_ban_note(request) + self.tool_allow_note(request)
            + self._delegated_readonly_note(request)
        )
        return f"{note}{input_mark_for(request)}" if note else ""

    #: The system prompt tells a delegated turn it has execution tools. On
    #: codex the turn runs read-only, so without this the model takes the
    #: work on and then fails at the first write.
    DELEGATED_READONLY_NOTE = (
        "\n\n[제약] 이번 위임 턴은 대체 엔진에서 읽기 전용으로 돈다. 위 지침에 "
        "실행 도구가 붙어 있다고 적혀 있어도 이 턴에는 없다. 파일을 고치거나 "
        "만들지 않고, 바깥에 쓰는 도구도 부르지 않는다. 넘겨받은 일 중 실행이 "
        "필요한 단계는 하겠다고 답하지 않고, 실행하지 못한 할 일로 적어 넘긴 봇에게 "
        "돌려준다.\n"
    )

    def _delegated_readonly_note(self, request: EngineRequest) -> str:
        if not request.delegated or self._sandbox_for(request) != "read-only":
            return ""
        return self.DELEGATED_READONLY_NOTE

    def _resume_prompt(self, request: EngineRequest) -> str:
        """Carries this turn's instructions in the prompt on a resumed turn.

        developer_instructions is pinned to the session's first turn: passing a
        new value on resume leaves the original in force. Without this the bot
        would answer a resumed turn with instructions from whenever the thread
        started -- a stale run id, prompt files edited since, knowledge picked
        for a different question.
        """
        return self.prompt_with_instructions(
            request, extra=self._delegated_readonly_note(request),
        )

    streams_progress = True

    # item.type of item.started/item.completed stands in for the tool name
    # (command_execution, file_change, web_search, agent_message). The two events
    # emit the same name back to back; ProgressLogReader merges consecutive repeats.
    def progress_tool_name(self, line: str) -> str:
        event = json_object_line(line)
        if event is None or event.get("type") not in ("item.started", "item.completed"):
            return ""
        item = event.get("item")
        if not isinstance(item, Mapping):
            return ""
        kind = item.get("type")
        return kind if isinstance(kind, str) else ""

    def new_session_id(self) -> str:
        # The real thread ID is minted by the CLI on first run. This is
        # only a placeholder until then — on resume it must be
        # replaced with the real value from session_id_from().
        return str(uuid.uuid4())

    def session_id_from(self, response: EngineResponse) -> str | None:
        return response.session_id


    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        # Read first even when the run failed: the thread ID and the tokens
        # already spent are the CLI's, not ours, and dropping them leaves the
        # slow-request report looking for a rollout file under a provisional
        # ID that names no transcript.
        stream = self._parse_jsonl(stdout)
        thread_id, text, usage_data, tool_errors = (
            stream.thread_id, stream.text, stream.usage, stream.tool_errors
        )
        salvaged = Usage.from_native(usage_data, CODEX_USAGE_KEY_MAP) if usage_data else None
        if returncode != 0:
            return EngineResponse.failure(
                "Codex 실행에 실패했습니다.", "nonzero_exit",
                detail=FailureDetail(exit_code=returncode), session_id=thread_id, usage=salvaged,
                raw={"stdout": stdout, "stderr": stderr, "returncode": returncode},
            )
        if stream.malformed:
            return EngineResponse.failure(
                "Codex 응답 형식을 읽지 못했습니다.", "bad_json",
                detail=FailureDetail(stdout_chars=len(stdout)), session_id=thread_id,
                usage=salvaged, raw={"stdout": stdout},
            )

        body = (text or "").strip()
        # elapsed stays 0.0/"unknown" — codex exec --json never emits a
        # duration field on any event. EngineRunner fills it from wall-clock
        # time instead.
        raw = {
            "thread_id": thread_id, "tool_errors": tool_errors, "usage": usage_data,
            "tools": stream.tools, "blocked": stream.blocked, "bypass": stream.bypass,
        }
        usage = Usage.from_native(usage_data, CODEX_USAGE_KEY_MAP)
        if not body:
            return EngineResponse.failure(
                "Codex 응답이 비어 있습니다.", "empty_response",
                detail=FailureDetail(tool_errors=len(tool_errors)), session_id=thread_id,
                usage=usage, raw=raw,
            )
        return EngineResponse(
            ok=True, body=body, session_id=thread_id, model_actual=None, elapsed=0.0,
            turns=None, usage=usage, raw=raw, failure_reason=None,
        )

    #: Credit exhaustion text. An account wall that blocks this and every later
    #: request, so it triggers a switch to the fallback engine.
    CREDIT_HINTS: ClassVar[tuple[str, ...]] = (
        "workspace is out of credits",
        "out of credits",
    )

    def detect_usage_limit(self, response: EngineResponse) -> UsageLimit | None:
        """Maps credit exhaustion to a usage limit; other failures give None.

        Codex reports credit exhaustion as exit code 1 plus a JSONL error event. Only
        errors the CLI itself raised are read: stderr, the message of a top-level
        ``error`` event, and error.message of ``turn.failed``. The rest of stdout (tool
        output, MCP results, model messages) is ignored; a turn that merely read code
        containing these phrases and failed otherwise would be misread as credit
        exhaustion and switch the engine.
        """
        if response.ok:
            return None
        raw = response.raw if isinstance(response.raw, Mapping) else {}
        lines = [*self._cli_error_messages(str(raw.get("stdout") or "")),
                 *str(raw.get("stderr") or "").splitlines()]
        for line in lines:
            low = line.lower()
            if any(hint in low for hint in self.CREDIT_HINTS):
                return UsageLimit(detail=line.strip(), source="hint")
        return None

    #: File under the engine home listing the models this login can use; preflight reads it.
    MODELS_CACHE_FILE: ClassVar[str] = "models_cache.json"

    #: CLI wording for a model the account cannot use.
    MODEL_UNSUPPORTED_HINTS: ClassVar[tuple[str, ...]] = (
        "model is not supported when using codex",
        "model_not_found",
    )

    def detect_model_unsupported(self, response: EngineResponse) -> str | None:
        if response.ok:
            return None
        raw = response.raw if isinstance(response.raw, Mapping) else {}
        lines = [*self._cli_error_messages(str(raw.get("stdout") or "")),
                 *str(raw.get("stderr") or "").splitlines()]
        for line in lines:
            if any(hint in line.lower() for hint in self.MODEL_UNSUPPORTED_HINTS):
                return line.strip()
        return None

    @staticmethod
    def _cli_error_messages(stdout: str) -> list[str]:
        messages: list[str] = []
        for line in jsonl_lines(stdout):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(event, Mapping):
                continue
            kind = event.get("type")
            if kind == "error":
                message = event.get("message")
            elif kind == "turn.failed":
                error = event.get("error")
                message = error.get("message") if isinstance(error, Mapping) else None
            else:
                continue
            if isinstance(message, str):
                messages.append(message)
        return messages

    #: Text meaning one model cannot take the request now. Unlike the account wall,
    #: switching models clears it.
    MODEL_OUTAGE_HINTS: ClassVar[tuple[str, ...]] = (
        "selected model is at capacity",
        "429 too many requests",
    )
    #: Account-level wall. Same for any model, so not read as a model outage.
    ACCOUNT_LIMIT_HINTS: ClassVar[tuple[str, ...]] = (
        "workspace is out of credits",
        "out of credits",
        "usage limit",
    )
    #: A turn whose output has one of these marks already ran tools; re-running it on
    #: another model would repeat the same writes, so never fall back.
    TOOL_EVENT_MARKS: ClassVar[tuple[str, ...]] = (
        'command_execution"',
        '"mcp_tool_call"',
        '"file_change"',
    )

    def detect_model_outage(self, stdout: str, stderr: str = "") -> bool:
        """Tells a single model's transient outage from other Codex failures; account
        limits are excluded.

        An account credit or usage limit is checked first and returns False even with a
        429 mixed in, since changing models does not help.
        """
        text = f"{stdout or ''}\n{stderr or ''}".lower()
        if any(hint in text for hint in self.ACCOUNT_LIMIT_HINTS):
            return False
        return any(hint in text for hint in self.MODEL_OUTAGE_HINTS)

    def tools_already_ran(self, stdout: str) -> bool:
        return any(mark in (stdout or "") for mark in self.TOOL_EVENT_MARKS)

    #: Output text when the sandbox blocked a write. The model did not do the task but
    #: the turn still ends successfully, so without catching this the failure is
    #: counted as a success.
    SANDBOX_BLOCKED_MARKS: ClassVar[tuple[str, ...]] = (
        "blocked by read-only sandbox",
        "patch rejected",
        "rejected by user approval settings",
        "Read-only file system",
    )
    #: Tools that can write files outside the sandbox. When the shell is blocked the
    #: model falls back to these, and since they skip the sandbox nothing records what
    #: was changed.
    SANDBOX_BYPASS_TOOLS: ClassVar[tuple[str, ...]] = (
        "browser.browser_run_code_unsafe",
    )

    @staticmethod
    def _item_text(item: Mapping[str, Any]) -> str:
        """Collects the item text searched for block phrases. The command itself
        (command/parsed_cmd/arguments) is excluded: words the model searched for would
        match and give false positives.
        """
        parts: list[str] = []
        for key, value in (item or {}).items():
            if key in ("command", "parsed_cmd", "arguments"):
                continue
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, (dict, list)):
                parts.append(json.dumps(value, ensure_ascii=False))
        return "\n".join(parts)

    @classmethod
    def _blocked_mark(cls, item: Mapping[str, Any]) -> str | None:
        text = cls._item_text(item).lower()
        for mark in cls.SANDBOX_BLOCKED_MARKS:
            if mark.lower() in text:
                return mark
        return None

    #: Text that appears only when the token was revoked. The CLI exits 1 for auth
    #: failures and other failures alike, so the code cannot tell them apart. A bare
    #: 401 is not enough: one MCP server returning 401 leaves codex's own login intact.
    AUTH_FAILURE_MARKERS: ClassVar[tuple[str, ...]] = (
        "refresh_token_invalidated",
        "token_revoked",
        "Please log out and sign in again",
        "Your session has ended. Please log in again",
    )
    def _failure_text(self, response: EngineResponse) -> str:
        """Reads stderr plus the CLI's own error events, never tool output in stdout.

        A turn killed mid-run carries command results in stdout; one that printed the
        marker text would otherwise read as an expired login.
        """
        raw = response.raw if isinstance(response.raw, Mapping) else {}
        return "\n".join([*str(raw.get("stderr") or "").splitlines(),
                          *self._cli_error_messages(str(raw.get("stdout") or ""))])

    AUTH_FAILURE_NOTE = "codex 로그인이 풀렸다. codex login 으로 다시 로그인해야 한다."

    @classmethod
    def _parse_jsonl(cls, output: str) -> _CodexStream:
        """Reads as far as the stream allows and says whether anything was
        unreadable, rather than raising. A run cut off mid-write leaves a
        truncated last line, and that is exactly when the events before it
        are worth keeping."""
        thread_id: str | None = None
        text = ""
        usage: dict[str, Any] = {}
        tool_errors: list[str] = []
        tools: list[str] = []
        blocked: list[str] = []
        bypass: list[str] = []
        malformed = False
        for line in jsonl_lines(output):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                malformed = True
                continue
            if not isinstance(event, dict):
                malformed = True
                continue
            kind = event.get("type")
            if kind == "thread.started":
                started = event.get("thread_id")
                if isinstance(started, str):
                    thread_id = started
                elif started is not None:
                    # A non-string ID would fail further down, where the type
                    # says it cannot happen.
                    malformed = True
            elif kind == "item.completed":
                item = event.get("item")
                if item is not None and not isinstance(item, Mapping):
                    malformed = True
                    continue
                item = item or {}
                item_type = item.get("type")
                if item_type == "agent_message" and isinstance(item.get("text"), str):
                    text = item["text"]
                elif item_type == "mcp_tool_call":
                    label = f"{item.get('server', '?')}.{item.get('tool', '?')}"
                    tools.append(label)
                    if item.get("status") == "failed":
                        error = item.get("error") or {}
                        message = error.get("message") if isinstance(error, Mapping) else None
                        tool_errors.append(f"{label} : {message or '실패'}")
                    if label in cls.SANDBOX_BYPASS_TOOLS and item.get("status") != "failed":
                        bypass.append(label)
                    mark = cls._blocked_mark(item)
                    if mark:
                        blocked.append(f"{label} : {mark}")
                elif item_type in ("command_execution", "async_command_execution"):
                    tools.append("shell")
                    mark = cls._blocked_mark(item)
                    if mark:
                        blocked.append(f"shell : {mark}")
                elif item_type == "error" and isinstance(item.get("message"), str):
                    tool_errors.append(item["message"])
            elif kind == "turn.completed":
                event_usage = event.get("usage")
                if isinstance(event_usage, dict):
                    usage = event_usage
        return _CodexStream(
            thread_id, text, usage, tool_errors, malformed, tools, blocked, bypass,
        )

    @staticmethod
    def _toml_string(value: str) -> str:
        """``-c key=value``'s value parses as TOML; JSON string escaping
        matches TOML's basic string escaping, so it's safe to reuse."""
        return json.dumps(value, ensure_ascii=False)
