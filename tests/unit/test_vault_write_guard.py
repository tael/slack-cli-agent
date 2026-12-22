"""guard/pretool/vault_write_guard: the vault worker needs an explicit save request."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch
from slack_cli_agent.guard.pretool import vault_write_guard as g


def _call(tmp_path: Path, request: str | None, subagent: str = "vault", tool: str = "Agent") -> hookkit.Call:
    data: dict[str, object] = {"tool_name": tool, "tool_input": {"subagent_type": subagent, "prompt": "x"}}
    if request is not None:
        path = tmp_path / "t.jsonl"
        row = {"type": "user", "message": {"role": "user", "content": request}}
        path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        data["transcript_path"] = str(path)
    return hookkit.Call(data)


@pytest.mark.parametrize("request_text", ["AutoRAG 가 뭐야?", "RAG 와 AutoRAG 차이를 설명해줘", "벡터 DB 비교"])
def test_denies_vault_on_concept_question(tmp_path: Path, request_text: str) -> None:
    result = g.check(_call(tmp_path, request_text))
    assert result is not None
    assert result.deny is not None
    assert g.MARKER in result.deny


@pytest.mark.parametrize(
    "request_text",
    [
        "AutoRAG 설명하고 노트로 저장해줘", "이거 볼트에 정리해 줘", "옵시디언 노트 작성해",
        "메모해 둬", "기록해줘", "지식 노트 추가",
    ],
)
def test_passes_vault_on_save_request(tmp_path: Path, request_text: str) -> None:
    assert g.check(_call(tmp_path, request_text)) is None


def test_only_current_utterance_counts(tmp_path: Path) -> None:
    prompt = "[10:00 김 -> 신지]\n노트로 저장해줘\n[10:05 김 -> 신지]\nAutoRAG 가 뭐야?"
    assert g.check(_call(tmp_path, prompt)) is not None


@pytest.mark.parametrize("subagent", ["lookup", "writer", "coder"])
def test_other_workers_pass(tmp_path: Path, subagent: str) -> None:
    assert g.check(_call(tmp_path, "AutoRAG 가 뭐야?", subagent)) is None


def test_other_tools_pass(tmp_path: Path) -> None:
    assert g.check(_call(tmp_path, "AutoRAG 가 뭐야?", tool="Bash")) is None


def test_unreadable_request_passes() -> None:
    assert g.check(hookkit.Call({"tool_name": "Agent", "tool_input": {"subagent_type": "vault"}})) is None


def test_registered_in_dispatch() -> None:
    assert "vault_write_guard" in [name for name, _, _ in dispatch.ORDER]
