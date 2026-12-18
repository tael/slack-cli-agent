"""The subagent definition type and the names the core gives its two special subagents.

Kept apart from profile.py so that default_agents.py, which builds these, and
profile.py, which loads and merges them, need not import each other.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..auth.tools import SKILL_TOOL
from ..core.errors import ConfigError
from ..core.secrets import redact

ADVISOR_NAME = "advisor"
#: The catch-all worker the main hands a call to when no other worker fits.
HANDOFF_NAME = "handoff"

# An agent name becomes the Agent tool's subagent_type, in the shape claude's
# own built-in agents use.
AGENT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


@dataclass(frozen=True)
class AgentDefinition:
    """One subagent claude receives through --agents.

    Only the claude engine reads these; codex and gemini have no such flag and
    leave the block unused. The subagent's tools are this list intersected with
    the turn's --tools, MCP approval follows the turn's --allowedTools, and
    --append-system-prompt does not reach the subagent -- `prompt` is all the
    standing instruction it gets.
    """

    name: str
    description: str
    prompt: str
    model: str = ""
    #: None inherits every tool of the turn, the Agent tool included.
    tools: tuple[str, ...] | None = None
    #: Where `prompt` came from. A relative path is resolved against the
    #: profile file's directory when the profile is loaded from disk; until
    #: then `prompt` stays empty.
    prompt_file: Path | None = None

    @classmethod
    def from_dict(cls, name: str, data: Any) -> AgentDefinition:
        if not AGENT_NAME_RE.fullmatch(name):
            raise ConfigError(f"agents 의 이름은 소문자, 숫자, -, _ 만 쓴다 : {redact(name)}")
        if not isinstance(data, Mapping):
            raise ConfigError(f"agents.{name} 은 객체여야 한다")
        description = str(data.get("description") or "").strip()
        if not description:
            raise ConfigError(f"agents.{name} 에 description 이 없다")
        prompt = data.get("prompt")
        prompt_file = data.get("prompt_file")
        if bool(prompt) == bool(prompt_file):
            raise ConfigError(f"agents.{name} 에는 prompt 와 prompt_file 중 하나만 적는다")
        model = data.get("model", "")
        if not isinstance(model, str):
            raise ConfigError(f"agents.{name}.model 은 문자열이어야 한다")
        tools = data.get("tools")
        if tools is not None:
            if (
                isinstance(tools, (str, bytes))
                or not isinstance(tools, Sequence)
                or not tools
                or not all(isinstance(t, str) and t.strip() for t in tools)
            ):
                raise ConfigError(f"agents.{name}.tools 는 비어 있지 않은 도구 이름 목록이어야 한다")
            tools = tuple(t.strip() for t in tools)
        definition = cls(
            name=name,
            description=description,
            prompt=str(prompt or "").strip(),
            model=model.strip(),
            tools=tools,
            prompt_file=Path(str(prompt_file)).expanduser() if prompt_file else None,
        )
        # An absolute file can be read now; a relative one waits for the
        # profile file's location (Profile._read).
        if definition.prompt_file is not None and definition.prompt_file.is_absolute():
            definition = definition.with_prompt_from(definition.prompt_file.parent)
        return definition

    def with_prompt_from(self, base_dir: Path) -> AgentDefinition:
        """Reads prompt_file, relative to base_dir when it is not absolute."""
        if self.prompt_file is None:
            return self
        path = self.prompt_file if self.prompt_file.is_absolute() else base_dir / self.prompt_file
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"agents.{self.name}.prompt_file 을 읽지 못했다 : {path}") from exc
        if not text:
            raise ConfigError(f"agents.{self.name}.prompt_file 이 비어 있다 : {path}")
        return replace(self, prompt=text, prompt_file=path)

    def cli_entry(self, *, with_skill: bool = False, mcp: tuple[str, ...] = ()) -> dict[str, Any]:
        """This definition as one value of the --agents JSON object. ``mcp`` (the turn's MCP tools) goes only to
        the handoff worker: the main calls no tool on a delegating turn, so one worker must hold them."""
        if not self.prompt:
            raise ConfigError(
                f"agents.{self.name} 의 prompt_file 이 아직 읽히지 않았다 : {self.prompt_file}"
            )
        entry: dict[str, Any] = {"description": self.description, "prompt": self.prompt}
        if self.model:
            entry["model"] = self.model
        if self.tools is not None:
            skill = (SKILL_TOOL,) if with_skill and SKILL_TOOL not in self.tools else ()
            turn_mcp = mcp if self.name == HANDOFF_NAME else ()
            entry["tools"] = list(dict.fromkeys([*self.tools, *skill, *turn_mcp]))
        return entry
