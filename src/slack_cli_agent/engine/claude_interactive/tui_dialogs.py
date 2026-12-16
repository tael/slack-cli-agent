"""Recognition of Claude Code startup dialogs from raw terminal output."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from enum import Enum

KEY_DOWN = "\x1b[B"
KEY_ENTER = "\r"
KEY_ESC = "\x1b"

# CSI sequences, OSC strings (BEL or ST terminated), charset selects, keypad modes.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>]")
_WHITESPACE = re.compile(r"\s+")

# The TUI redraws partially and positions text with cursor moves, so spacing is
# unreliable: markers are matched with all whitespace removed. Footers are
# compared case-insensitively (the screen keeps its original case).
UNKNOWN_DIALOG_FOOTERS = ("entertoconfirm", "esctocancel", "esctoexit")

BUFFER_LIMIT = 6000
UNKNOWN_TAIL = 800


def strip_screen(text: str) -> str:
    return _WHITESPACE.sub("", _ANSI.sub("", text))


@dataclass(frozen=True)
class KeyTiming:
    # Keys sent sooner leave the cursor on "No" (measured).
    before: float = 1.2
    between: float = 1.0


DEFAULT_KEY_TIMING = KeyTiming()


@dataclass(frozen=True)
class DialogSpec:
    label: str
    marker: str
    keys: tuple[str, ...]
    repeatable: bool = False


ADD_DIR_DIALOG = DialogSpec("add_dir", "Yes,addit", (KEY_DOWN, KEY_ENTER), repeatable=True)
FOLDER_TRUST_DIALOG = DialogSpec("folder_trust", "Yes,Itrustthisfolder", (KEY_DOWN, KEY_ENTER))
CHROME_EXTENSION_DIALOG = DialogSpec("chrome_extension", "ClaudeinChromeextensiondetected", (KEY_ESC,))

DEFAULT_DIALOGS: tuple[DialogSpec, ...] = (ADD_DIR_DIALOG, FOLDER_TRUST_DIALOG, CHROME_EXTENSION_DIALOG)


#: Raw output kept per stripped character of the limit; escapes inflate raw text.
RAW_LIMIT_FACTOR = 4


class ScreenBuffer:
    """Rolling whitespace-free view of recent terminal output."""

    def __init__(self, limit: int = BUFFER_LIMIT) -> None:
        self._limit = limit
        self._raw = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    @property
    def text(self) -> str:
        # Stripped over the joined raw tail: an escape sequence or a UTF-8
        # character split across two reads must not leave "[13G" behind
        # (measured: it broke the "Yes, add it" match on every turn).
        return strip_screen(self._raw)[-self._limit :]

    def feed(self, chunk: bytes | str) -> None:
        raw = self._decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        self._raw = (self._raw + raw)[-RAW_LIMIT_FACTOR * self._limit :]

    def clear(self) -> None:
        self._raw = ""


class DialogKind(Enum):
    NONE = "none"
    KNOWN = "known"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DialogMatch:
    kind: DialogKind
    spec: DialogSpec | None = None
    tail: str = ""


NO_DIALOG = DialogMatch(DialogKind.NONE)


def detect_dialog(
    screen: str,
    dialogs: tuple[DialogSpec, ...] = DEFAULT_DIALOGS,
    handled: frozenset[str] = frozenset(),
) -> DialogMatch:
    """Match the first known dialog not yet answered, else flag an unrecognised one.

    A known dialog already answered (non-repeatable) is neither answered again
    nor reported as unknown.
    """
    known_visible = False
    for spec in dialogs:
        if spec.marker not in screen:
            continue
        known_visible = True
        if spec.repeatable or spec.label not in handled:
            return DialogMatch(DialogKind.KNOWN, spec)
    if known_visible:
        return NO_DIALOG
    tail = screen[-UNKNOWN_TAIL:]
    folded = tail.casefold()
    if any(footer in folded for footer in UNKNOWN_DIALOG_FOOTERS):
        return DialogMatch(DialogKind.UNKNOWN, tail=tail)
    return NO_DIALOG
