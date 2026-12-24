"""Files an engine call hands to the engine's hooks, named to them through the environment."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path

from ..guard.pretool.plan_gate import PLAN_GATE_ENV
from ..storage.atomic_file import write_text_atomic
from .base import EngineRequest

log = logging.getLogger(__name__)

PROMPT_MANIFEST_ENV = "SCA_PROMPT_MANIFEST"
PROMPT_SENT_SHA_ENV = "SCA_PROMPT_SENT_SHA256"
PROMPT_ENV_NAMES = (PROMPT_MANIFEST_ENV, PROMPT_SENT_SHA_ENV)
#: Set per turn, so never taken from the parent process: a sim started inside a bot turn
#: inherits that turn's PLAN_GATE, and its hook then names a planner this turn does not have.
PER_TURN_ENV_NAMES = (*PROMPT_ENV_NAMES, PLAN_GATE_ENV)
MANIFEST_RETENTION_SEC = 30 * 86400
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def write_review_knowledge(text: str) -> Path | None:
    """Writes `text` to a private temp file and returns its path, or None
    when there is nothing to write or the write fails. A failure only means
    the Stop hook's verify runs without knowledge, as it did before."""
    if not text:
        return None
    try:
        fd, name = tempfile.mkstemp(prefix="sca-knowledge-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        log.warning("검수용 지식 파일을 쓰지 못했다", exc_info=True)
        return None
    return Path(name)


def prompt_manifest_env(request: EngineRequest, directory: Path | None) -> dict[str, str]:
    """Env naming the session's prompt manifest for the Langfuse hook.

    claude --resume does not apply --append-system-prompt (engine/claude.py), so
    the prompt in force on a resumed turn is the one the session opened with.
    The manifest is written only when a session opens and outlives the call so
    the turns resuming it can name it; the sent sha shows when they differ.
    """
    session_id = request.session_id or ""
    if directory is None or not request.system_prompt or not _SESSION_ID.fullmatch(session_id):
        return {}
    sent = hashlib.sha256(request.system_prompt.encode("utf-8")).hexdigest()
    path = directory / f"{session_id}.json"
    if not request.resume:
        manifest = {
            "session_id": session_id,
            "written_at": time.time(),
            "sha256": sent,
            "bytes": len(request.system_prompt.encode("utf-8")),
            "sections": list(request.budget_report.get("system_prompt_sections") or []),
            "section_bytes": dict(request.budget_report.get("system_prompt_section_bytes") or {}),
            "system_prompt": request.system_prompt,
        }
        try:
            _prune(directory)
            write_text_atomic(path, json.dumps(manifest, ensure_ascii=False))
        except OSError:
            log.warning("프롬프트 manifest 를 쓰지 못했다 : %s", path, exc_info=True)
    env = {PROMPT_SENT_SHA_ENV: sent}
    if path.is_file():
        env[PROMPT_MANIFEST_ENV] = str(path)
    return env


def _prune(directory: Path) -> None:
    if not directory.is_dir():
        return
    cutoff = time.time() - MANIFEST_RETENTION_SEC
    for old in directory.glob("*.json"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
