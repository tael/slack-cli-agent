"""Exception hierarchy, grouped by what the caller can recover from."""

from __future__ import annotations


class AgentError(Exception):
    pass


class ConfigError(AgentError):
    pass


class MissingPromptError(ConfigError):
    # No fallback to a default prompt — that would mean answering without the guard text.
    pass


class EngineError(AgentError):
    pass


class UsageLimitError(EngineError):
    # Signals the fallback-engine switch, not just a generic engine failure.
    pass


class SlackError(AgentError):
    pass


class PartialPostError(SlackError):
    """A post that failed after some of its chunks were already up.

    Posting the whole body again would repeat those chunks in the thread.
    """

    def __init__(self, message: str, *, sent: int) -> None:
        super().__init__(message)
        self.sent = sent


class HistoryUnavailable(SlackError):
    # An empty result from the history lookup, distinct from "there is no history".
    pass
