"""How much text one engine call puts in front of the model.

Kept apart from EngineCapabilities: that says what an engine guarantees, this
says what it costs.

Only sizes and kinds, never the text itself -- the audit file is readable by
people who are not allowed to read the prompts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Instructions ride their own CLI argument, outside the conversation.
INSTRUCTION_TRANSPORT_NATIVE = "native_system"
#: Instructions are folded into the user prompt, in the same layer as the
#: Slack input. On a resumed session they join that session's context.
INSTRUCTION_TRANSPORT_USER_PROMPT = "user_prompt"


@dataclass(frozen=True)
class PayloadFootprint:
    """Sizes in UTF-8 bytes. Character counts read Korean at a third of its cost."""

    instruction_bytes: int
    user_prompt_bytes: int
    #: What the engine adapter adds on its own -- readable-path notes, the
    #: untrusted-input mark. Separated so a growing prompt isn't blamed on
    #: the adapter or the other way round. CLI-side overhead the model never
    #: sees is not counted: this measures what the model reads.
    adapter_added_bytes: int
    instruction_transport: str
    #: true means N resumes cost N times the instruction size.
    instruction_replayed_on_resume: bool
    mcp_servers_attached: int | None = None
    #: None: the engine did not close the tool set or did not count it. Empty tuple: no builtin tool is open.
    tools_builtin: tuple[str, ...] | None = None
    tools_allowed: tuple[str, ...] | None = None
    tools_disallowed: tuple[str, ...] | None = None

    @property
    def total_bytes(self) -> int:
        return self.instruction_bytes + self.user_prompt_bytes + self.adapter_added_bytes

    def as_audit_dict(self) -> dict[str, Any]:
        extra: dict[str, Any] = (
            {} if self.mcp_servers_attached is None
            else {"mcp_servers_attached": self.mcp_servers_attached}
        )
        for key, names in (
            ("tools_builtin", self.tools_builtin),
            ("tools_allowed", self.tools_allowed),
            ("tools_disallowed", self.tools_disallowed),
        ):
            if names is not None:
                extra[key] = list(names)
        return {
            "instruction_bytes": self.instruction_bytes,
            "user_prompt_bytes": self.user_prompt_bytes,
            "adapter_added_bytes": self.adapter_added_bytes,
            "total_bytes": self.total_bytes,
            "instruction_transport": self.instruction_transport,
            "instruction_replayed_on_resume": self.instruction_replayed_on_resume,
            **extra,
        }


def utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))
