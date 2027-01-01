"""guard/hookkit: the deny reply, shell splitting and transcript reading the
hook scripts share."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit


def test_deny_writes_pretooluse_rejection_line(capsys: pytest.CaptureFixture[str]) -> None:
    hookkit.deny("거부 이유")
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "거부 이유",
        },
    }


def test_append_jsonl_passes_even_if_path_missing_or_unwritable(tmp_path: Path) -> None:
    hookkit.append_jsonl(None, {"a": 1})
    log = tmp_path / "d" / "log.jsonl"
    hookkit.append_jsonl(log, {"a": "가"})
    hookkit.append_jsonl(log, {"a": 2})
    assert [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] == [{"a": "가"}, {"a": 2}]
    blocker = tmp_path / "file"
    blocker.write_text("x")
    hookkit.append_jsonl(blocker / "log.jsonl", {"a": 1})


@pytest.mark.parametrize(
    ("command", "segments"),
    [
        ("cd /a && grep -r x .", ["cd /a", "grep -r x ."]),
        ("a; b | c || d & e", ["a", "b", "c", "d", "e"]),
        ("grep 'a|b;c' f", ["grep 'a|b;c' f"]),
        ('echo "x && y"', ['echo "x && y"']),
        ("find . -exec rm {} \\; ; ls", ["find . -exec rm {} \\;", "ls"]),
        ("ls 2>&1 | head", ["ls 2>&1", "head"]),
        ("ls &> out", ["ls &> out"]),
        ("echo $(find /tmp -name x) done", ["echo", "find /tmp -name x", "done"]),
        ('echo "$(cat "$(ls)")" ok', ['echo "', 'cat "', "ls", '"', '" ok']),
        ("x=`pwd`; ls", ["x=", "pwd", "ls"]),
        ("(cd /a; make) && ls", ["cd /a", "make", "ls"]),
        ("ls # 주석; rm -rf /", ["ls"]),
        ("a\nb", ["a", "b"]),
        ("cat > f <<'EOF'\ngrep -r x .\nEOF\nls", ["cat > f <<'EOF'", "ls"]),
        ("cat <<-END > f\n\tgrep -r x .\n\tEND", ["cat <<-END > f"]),
        ("cat <<EOF > f\nx\nEOF", ["cat <<EOF > f"]),
        ("bash <<'EOF'\nfind / -name x\nEOF", ["bash <<'EOF'", "find / -name x", "EOF"]),
        ("cat <<< 'here string'; ls", ["cat <<< 'here string'", "ls"]),
    ],
)
def test_split_segments(command: str, segments: list[str]) -> None:
    assert [s.strip() for s in hookkit.split_segments(command)] == segments


def test_split_segments_are_substrings_of_the_original_text() -> None:
    command = "cd /a && echo \"$(find / -name x)\" | wc -l"
    for segment in hookkit.split_segments(command):
        assert segment in command


def test_strip_heredocs_removes_only_the_non_executing_body() -> None:
    assert hookkit.strip_heredocs("cat > f <<EOF\nwhile true; do sleep 1; done\nEOF\nls") == "cat > f <<EOF\nls"
    kept = "bash <<EOF\nwhile true; do sleep 1; done\nEOF"
    assert hookkit.strip_heredocs(kept) == kept
    assert hookkit.strip_heredocs("python - <<EOF\nx\nEOF", lambda head: True) == "python - <<EOF\nx\nEOF"


def test_command_segments_follows_cd() -> None:
    got = [(s.words, s.cwd) for s in hookkit.command_segments(
        "cd /a && cd b; grep . ; (cd /x && make) && ls; cd $X && ls", "/s",
    )]
    assert got == [
        (("cd", "/a"), "/s"),
        (("cd", "b"), "/a"),
        (("grep", "."), "/a/b"),
        (("cd", "/x"), "/a/b"),
        (("make",), "/x"),
        (("ls",), "/a/b"),
        (("cd", "$X"), "/a/b"),
        (("ls",), None),
    ]


def test_command_segments_home_and_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/h")
    cwds = [s.cwd for s in hookkit.command_segments("cd ~/p && a; cd -P /q && b; cd && c; cd - && d", "/s")]
    assert cwds == ["/s", "/h/p", "/h/p", "/q", "/q", "/h", "/h", None]


@pytest.mark.parametrize(
    ("path", "cwd", "expected"),
    [
        ("/a/../b", None, "/b"),
        ("x/y", "/s", "/s/x/y"),
        ("x", None, None),
        ("$PROJ/x", "/s", None),
        ("~other/x", "/s", None),
    ],
)
def test_resolve(path: str, cwd: str | None, expected: str | None) -> None:
    assert hookkit.resolve(path, cwd) == expected


def _user(content: Any) -> dict[str, Any]:
    return {"type": "user", "message": {"content": content}}


@pytest.mark.parametrize(
    ("row", "human"),
    [
        (_user("조사해 줘"), True),
        (_user([{"type": "text", "text": "조사해 줘"}]), True),
        (_user([{"type": "image"}, {"type": "text", "text": "이 그림"}]), True),
        (_user([{"type": "document"}]), True),
        (_user([{"type": "tool_result", "content": "ok"}]), False),
        (_user("Stop hook feedback:\n다시 확인"), False),
        (_user([{"type": "text", "text": "Stop hook feedback: x"}]), False),
        ({"type": "assistant", "message": {"content": "x"}}, False),
        ({"type": "user"}, False),
    ],
)
def test_is_human_input(row: dict[str, Any], human: bool) -> None:
    assert hookkit.is_human_input(row) is human


def test_rows_since_human_input() -> None:
    rows = [_user("첫 요청"), {"type": "assistant"}, _user("Stop hook feedback: x"), _user("둘째 요청"), {"type": "x"}]
    assert hookkit.rows_since_human_input(rows) == rows[3:]
    assert hookkit.rows_since_human_input(rows[1:3]) == rows[1:3]


def test_call_records_reach_back_to_the_request_but_not_past_it(tmp_path: Path) -> None:
    def user(text: str, **extra: object) -> dict[str, object]:
        return {"type": "user", "message": {"content": text}, **extra}

    filler = [{"n": n, "pad": "x" * (hookkit.TAIL_BYTES // 10)} for n in range(60)]
    rows = [user("앞 요청"), *filler, user("이번 요청"), *filler[:15], user("Stop hook feedback: 다시", isMeta=True)]
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    records = hookkit.Call({"transcript_path": str(path)}, {}).records()

    assert user("이번 요청") in records
    assert user("앞 요청") not in records


def test_read_records_reads_only_the_tail_and_skips_broken_lines(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    lines = [json.dumps({"n": i}) for i in range(50)]
    path.write_text("\n".join([*lines[:49], "{broken", "[1]", lines[49]]) + "\n", encoding="utf-8")
    assert hookkit.read_records(path, tail_bytes=None)[-1] == {"n": 49}
    assert len(hookkit.read_records(path, tail_bytes=None)) == 50
    tail = hookkit.read_records(path, tail_bytes=40)
    assert 0 < len(tail) < 5
    assert tail[-1] == {"n": 49}
    assert hookkit.read_records(tmp_path / "없음.jsonl") == []


def _assistant(message_id: str, *uses: tuple[str, str]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "content": [{"type": "tool_use", "id": i, "name": n, "input": {}} for i, n in uses],
        },
    }


def _result(tool_use_id: str, text: str) -> dict[str, Any]:
    return _user([{"type": "tool_result", "tool_use_id": tool_use_id, "content": [{"type": "text", "text": text}]}])


def test_responses_since_prompt_bundles_responses_and_marks_rejections() -> None:
    records = [
        _user("옛 요청"),
        _assistant("old", ("u0", "Read")),
        _user("새 요청"),
        _assistant("m1", ("u1", "Read")),
        _assistant("m1", ("u2", "Grep")),
        _result("u1", "ok"),
        _result("u2", "PreToolUse:Grep hook error: [표식] 막음"),
        _assistant("m2", ("u3", "Bash")),
    ]
    responses = hookkit.responses_since_prompt(records, "[표식]")
    assert [(r.message_id, [u.name for u in r.uses]) for r in responses] == [("m1", ["Read", "Grep"]), ("m2", ["Bash"])]
    assert [u.denied for u in responses[0].uses] == [False, True]
    assert responses[0].uses[0].result == "ok"
    assert not any(u.denied for r in hookkit.responses_since_prompt(records) for u in r.uses)


def _script_rows(script: str, call: str, text: str) -> list[dict[str, Any]]:
    """What Claude Code records for one Bash call of a REPL script."""
    use = {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": "poll"}}
    shown = {"type": "tool_result", "tool_use_id": call, "content": ""}
    return [
        {"type": "host-row", "ranByToolUseId": script, "block": use},
        {"type": "host-row", "ranByToolUseId": script, "block": {**shown, "content": "not saved"}},
        {"type": "assistant", "message": {"id": f"m-{script}", "content": [
            {"type": "tool_use", "id": script, "name": "REPL", "input": {"code": "x"}}]}},
        {"type": "assistant", "ranByToolUseId": script, "message": {"id": f"own-{call}", "content": [use]}},
        {"type": "user", "message": {"content": [shown]}, "hostContent": [{**shown, "content": text}]},
    ]


def test_calls_of_a_script_join_the_response_that_ran_it_with_their_real_results() -> None:
    records = [
        {"type": "user", "message": {"content": "해 줘"}},
        *_script_rows("s1", "a", "첫 결과"),
        *_script_rows("s2", "b", "Permission denied for Bash: [표식] 사유"),
    ]
    responses = hookkit.responses_since_prompt(records, "[표식]")
    assert [r.message_id for r in responses] == ["m-s1", "m-s2"]
    assert [[u.tool_use_id for u in r.uses] for r in responses] == [["a", "s1"], ["b", "s2"]]
    first, second = responses[0].uses[0], responses[1].uses[0]
    assert (first.ran_by, first.result, first.denied) == ("s1", "첫 결과", False)
    assert second.denied
    assert hookkit.is_hook_denied(second.result or "")


def test_a_running_script_call_is_on_record_without_a_result() -> None:
    records = [{"type": "user", "message": {"content": "해 줘"}}, *_script_rows("s1", "a", "x")[:2]]
    responses = hookkit.responses_since_prompt(records)
    use = hookkit.find_use(responses, "a")
    assert use is not None
    assert (use.ran_by, use.result) == ("s1", None)
    assert hookkit.find_use(responses, "없음") is None
