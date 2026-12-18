
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from slack_cli_agent.core.markers import ELAPSED_MODEL_LINE
from slack_cli_agent.engine.transcript import ClaudeTranscriptReader, claude_project_slug
from slack_cli_agent.engine.usage import Usage
from slack_cli_agent.guard.plan_agent import PLANNER_NAME
from slack_cli_agent.slack.publisher import MessagePublisher

# apply_stats_footer never reads self
NO_PUBLISHER = cast(MessagePublisher, None)
USAGE = Usage(input_tokens=14, output_tokens=5000, cache_creation_tokens=18000, cache_read_tokens=490000)


def _footer(**kw: Any) -> str:
    return MessagePublisher.apply_stats_footer(
        NO_PUBLISHER, "본문", "claude-opus-5", True, elapsed=89, effort="medium", usage=USAGE, **kw)


def test_label_is_main_model() -> None:
    out = _footer()
    assert "> 주 실행모델 : claude-opus-5 · medium" in out
    assert "> 실행 모델" not in out


def test_subagent_line_is_last_and_deduped() -> None:
    out = _footer(subagents=["lookup", "analyst", "lookup", "advisor"])
    assert out.splitlines()[-1] == "> 사용한 서브에이전트 : lookup, analyst, advisor"


def test_empty_list_says_none_and_none_omits_line() -> None:
    assert _footer(subagents=[]).splitlines()[-1] == "> 사용한 서브에이전트 : 없음"
    assert "사용한 서브에이전트" not in _footer()


def test_echoed_footer_lines_are_stripped_before_append() -> None:
    echoed = _footer(subagents=["lookup"])
    again = MessagePublisher.apply_stats_footer(
        NO_PUBLISHER, echoed, "m2", True, elapsed=1, effort=None, usage=USAGE, subagents=["coder"])
    assert again.count("주 실행모델") == 1
    assert again.count("사용한 서브에이전트") == 1
    assert again.count("> 토큰 :") == 1
    assert again.count("캐시 적중률") == 1
    assert "coder" in again and "lookup" not in again


def test_old_label_still_stripped() -> None:
    assert ELAPSED_MODEL_LINE.sub("", "답\n> 실행 모델 : x").strip() == "답"


def _line(ts: float, role: str, content) -> str:
    stamp = datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": role, "timestamp": stamp, "message": {"role": role, "content": content}})


def test_reader_lists_subagents_since_turn_start(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    folder = tmp_path / ".claude" / "projects" / claude_project_slug(workdir)
    folder.mkdir(parents=True)
    rows = [
        _line(100, "assistant", [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "old"}}]),
        _line(200, "user", [{"type": "text", "text": "질문"}]),
        _line(201, "assistant", [
            {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "lookup"}},
            {"type": "tool_use", "name": "Bash", "input": {}},
            {"type": "tool_use", "name": "Task", "input": {}},
            {"type": "tool_use", "name": "Agent", "input": {"subagent_type": PLANNER_NAME}},
        ]),
    ]
    (folder / "s1.jsonl").write_text("\n".join(rows))
    reader = ClaudeTranscriptReader(workdir, home=tmp_path)
    assert reader.turn_subagent_names("s1", 150) == ("lookup", "general-purpose")
    assert reader.turn_subagent_names("missing", 0) is None


def test_tool_lines_count_sorted_and_none_omits() -> None:
    out = _footer(subagents=[], tools_used=["Read", "Bash", "Bash", "Grep", "Read", "Bash"],
                  tools_blocked=["Bash"])
    assert out.splitlines()[-2:] == ["> 사용한 도구 : Bash 3, Read 2, Grep 1", "> 블로킹된 도구 : Bash 1"]
    empty = _footer(tools_used=[], tools_blocked=[])
    assert empty.splitlines()[-2:] == ["> 사용한 도구 : 없음", "> 블로킹된 도구 : 없음"]
    assert "사용한 도구" not in _footer(subagents=[])


def test_echoed_tool_lines_are_stripped() -> None:
    echoed = _footer(tools_used=["Bash"], tools_blocked=[])
    again = MessagePublisher.apply_stats_footer(
        NO_PUBLISHER, echoed, "m2", True, elapsed=1, effort=None, usage=USAGE)
    assert "사용한 도구" not in again and "블로킹된 도구" not in again


def test_failed_tools_line_only_when_nonempty_and_stripped() -> None:
    out = _footer(tools_used=["Bash"], tools_blocked=[], tools_failed=["Agent(web-fetch)", "Bash", "Bash"])
    assert out.splitlines()[-1] == "> 실패한 도구 : Bash 2, Agent(web-fetch) 1"
    assert "실패한 도구" not in _footer(tools_used=["Bash"], tools_blocked=[], tools_failed=[])
    again = MessagePublisher.apply_stats_footer(
        NO_PUBLISHER, out, "m2", True, elapsed=1, effort=None, usage=USAGE)
    assert "실패한 도구" not in again


def test_reader_names_failed_tools_with_subagent_type(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    folder = tmp_path / ".claude" / "projects" / claude_project_slug(workdir)
    folder.mkdir(parents=True)
    rows = [
        _line(201, "assistant", [
            {"type": "tool_use", "id": "a", "name": "Agent", "input": {"subagent_type": "web-fetch"}},
            {"type": "tool_use", "id": "b", "name": "WebFetch", "input": {}},
            {"type": "tool_use", "id": "c", "name": "Read", "input": {}},
        ]),
        _line(202, "user", [
            {"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "403 Forbidden"},
            {"type": "tool_result", "tool_use_id": "b", "is_error": True, "content": "403"},
            {"type": "tool_result", "tool_use_id": "c", "content": "ok"},
        ]),
    ]
    (folder / "s1.jsonl").write_text("\n".join(rows))
    reader = ClaudeTranscriptReader(workdir, home=tmp_path)
    assert reader.turn_failed_tool_names("s1", 150) == ("Agent(web-fetch)", "WebFetch")
    assert reader.turn_failed_tool_names("missing", 0) is None


def test_reader_counts_main_thread_tools_and_blocks(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    folder = tmp_path / ".claude" / "projects" / claude_project_slug(workdir)
    folder.mkdir(parents=True)

    def use(i: str, name: str) -> dict:
        return {"type": "tool_use", "id": i, "name": name, "input": {}}

    def res(i: str, text) -> dict:
        return {"type": "tool_result", "tool_use_id": i, "is_error": True, "content": text}

    rows = [
        _line(100, "assistant", [use("o", "Old")]),
        _line(201, "assistant", [use("a", "Bash"), use("b", "Bash"), use("c", "Read"), use("d", "Grep")]),
        _line(202, "user", [
            res("a", "PreToolUse:Bash hook error: no"),
            res("b", "Exit code 1\nPermission denied"),
            res("c", [{"type": "text", "text": "File does not exist."}]),
            res("d", "Claude requested permissions to use Grep, but you haven't granted it yet."),
        ]),
    ]
    side = json.loads(_line(203, "assistant", [use("s", "Edit")]))
    side["isSidechain"] = True
    (folder / "s1.jsonl").write_text("\n".join([*rows, json.dumps(side)]))
    reader = ClaudeTranscriptReader(workdir, home=tmp_path)
    assert reader.turn_tool_usage("s1", 150) == (("Bash", "Bash", "Read", "Grep"), ("Bash", "Grep"))
    assert reader.turn_tool_usage("missing", 0) is None
