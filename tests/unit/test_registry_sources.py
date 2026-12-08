from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

from slack_cli_agent.registry.check import run_check
from slack_cli_agent.registry.health import check_source
from slack_cli_agent.registry.sources import load_sources, parse_source

PY = shlex.quote(sys.executable)


def _text(**over: str) -> str:
    fields = {
        "name": "web",
        "description": "웹 검색. 최신 정보가 필요할 때 뒤진다",
        "access": "builtin:WebSearch",
        "kind": "read",
        "capabilities": "[web.search, web.fetch]",
        "enabled": "true",
    }
    fields.update(over)
    lines = [f"{k}: {v}" for k, v in fields.items() if v != "<없음>"]
    return "---\n" + "\n".join(lines) + "\n---\n본문\n"


def _put(root: Path, name: str, text: str) -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SOURCE.md").write_text(text, encoding="utf-8")


def test_a_normal_item_is_read():
    s = parse_source(_text(health="true"), "web", Path("x"))
    assert (s.name, s.kind, s.enabled, s.health) == ("web", "read", True, "true")
    assert s.capabilities == ("web.search", "web.fetch")


def test_omitted_enabled_means_on():
    assert parse_source(_text(enabled="<없음>"), "web", Path("x")).enabled is True


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"name": "other"}, "디렉터리 이름"),
        ({"name": "<없음>"}, "name"),
        ({"description": "<없음>"}, "description"),
        ({"access": "<없음>"}, "access"),
        ({"kind": "write2"}, "kind"),
        ({"kind": "<없음>"}, "kind"),
        ({"capabilities": "[]"}, "capabilities"),
        ({"capabilities": "[Web Search]"}, "능력 이름"),
        ({"capabilities": "web.search"}, "목록"),
        ({"enabled": "yes"}, "enabled"),
        ({"health": "[a]"}, "health"),
        ({"typo_key": "1"}, "알 수 없는 키"),
        ({"access": "gh --token ghp_abcdefghijklmnopqrstuvwxyz0123456789"}, "비밀"),
        ({"health": "curl -H xoxb-1234567890-abcdef"}, "비밀"),
    ],
)
def test_rejects_invalid_item_with_reason(over, reason):
    from slack_cli_agent.registry.sources import SourceError

    with pytest.raises(SourceError, match=reason):
        parse_source(_text(**over), "web", Path("x"))


def test_rejects_secret_in_body_too():
    from slack_cli_agent.registry.sources import SourceError

    with pytest.raises(SourceError, match="비밀"):
        parse_source(_text() + "sk-ant-abcdefghijklmnopqrstuv\n", "web", Path("x"))


def test_rejects_only_invalid_items_and_loads_rest(tmp_path):
    _put(tmp_path, "web", _text())
    _put(tmp_path, "bad", _text(name="bad", kind="nope"))
    (tmp_path / "nofile").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "README.md").write_text("x")
    load = load_sources(tmp_path)
    assert load.error == ""
    assert [s.name for s in load.sources] == ["web"]
    assert {r.name: r.reason for r in load.rejected}.keys() == {"bad", "nofile"}
    assert "SOURCE.md 가 없다" in {r.name: r.reason for r in load.rejected}["nofile"]


def test_without_a_root_it_is_a_whole_error(tmp_path):
    load = load_sources(tmp_path / "없음")
    assert load.error and not load.sources


def test_rejects_only_that_item_for_unreadable_file(tmp_path):
    _put(tmp_path, "web", _text())
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "SOURCE.md").write_bytes(b"\xff\xfe\x00bad")
    load = load_sources(tmp_path)
    assert [s.name for s in load.sources] == ["web"]
    assert [r.name for r in load.rejected] == ["bin"]



def _src(**over: str):
    return parse_source(_text(**over), "web", Path("x"))


def test_health_exit_code_0_is_ok_otherwise_fail():
    ok = check_source(_src(health=f"{PY} -c 'import sys; sys.exit(0)'"))
    bad = check_source(_src(health=f"{PY} -c 'import sys; sys.exit(3)'"))
    assert ok.status == "ok"
    assert bad.status == "fail" and "3" in bad.detail


def test_health_stderr_keeps_last_line_in_reason_and_truncates_length():
    r = check_source(_src(health=f"{PY} -c 'import sys; sys.stderr.write(\"x\"*500); sys.exit(1)'"))
    assert r.status == "fail" and len(r.detail) < 200


def test_health_without_command_is_fail():
    r = check_source(_src(health="no-such-cli-zzz --version"))
    assert r.status == "fail" and "찾지 못" in r.detail


def test_health_timeout_is_fail():
    r = check_source(_src(health=f"{PY} -c 'import time; time.sleep(5)'"), timeout=0.3)
    assert r.status == "fail" and "시간 초과" in r.detail


def test_health_argument_expands_tilde_to_home(tmp_path):
    (tmp_path / "f").write_text("x")
    r = check_source(_src(health=f"{PY} -c 'import sys,os; sys.exit(0 if os.path.exists(sys.argv[1]) else 4)' ~/f"))
    assert r.status == "ok"


def test_without_health_checks_path_existence(tmp_path):
    (tmp_path / "d").mkdir()
    assert check_source(_src(access=str(tmp_path / "d"))).status == "ok"
    assert check_source(_src(access="~/d")).status == "ok"
    miss = check_source(_src(access=str(tmp_path / "없는경로")))
    assert miss.status == "fail" and "없는경로" in miss.detail


def test_cli_without_health_checks_executable_existence():
    assert check_source(_src(access=f"{PY} --version")).status == "ok"
    assert check_source(_src(access="no-such-cli-zzz run")).status == "fail"


def test_a_built_in_tool_is_skip_not_failure():
    r = check_source(_src(access="builtin:WebSearch,WebFetch"))
    assert r.status == "skip"


def test_a_disabled_source_is_not_inspected():
    r = check_source(_src(enabled="false", health="false"))
    assert r.status == "skip" and "enabled" in r.detail



def test_the_review_exits_1_when_there_is_a_failure(tmp_path):
    _put(tmp_path / "sources", "web", _text())
    _put(tmp_path / "sources", "ghost", _text(name="ghost", access=str(tmp_path / "없는경로")))
    rows, code = run_check(tmp_path)
    by = {(r.kind, r.name): r for r in rows}
    assert code == 1
    assert by[("source", "web")].status == "skip"
    assert by[("source", "ghost")].status == "fail"


def test_the_review_exits_0_when_all_are_ok_or_skip(tmp_path):
    _put(tmp_path / "sources", "web", _text())
    (tmp_path / "d").mkdir()
    _put(tmp_path / "sources", "d", _text(name="d", access=str(tmp_path / "d")))
    _, code = run_check(tmp_path)
    assert code == 0


def test_rejected_item_is_also_exit_1_and_stays_as_row(tmp_path):
    _put(tmp_path / "sources", "bad", _text(name="bad", kind="x"))
    rows, code = run_check(tmp_path)
    assert code == 1 and rows[0].status == "reject"


def test_without_a_root_it_is_exit_1(tmp_path):
    rows, code = run_check(tmp_path / "없음")
    assert code == 1 and rows[0].status == "fail"


def test_checks_together_when_a_workflows_directory_exists(tmp_path):
    _put(tmp_path / "sources", "web", _text())
    wf = tmp_path / "workflows" / "w"
    wf.mkdir(parents=True)
    (wf / "WORKFLOW.md").write_text(
        "---\nid: w\ndescription: d\ncapabilities: [web.search]\nverify: off\n---\n본문\n", encoding="utf-8"
    )
    (tmp_path / "workflows" / "x").mkdir()
    (tmp_path / "workflows" / "x" / "WORKFLOW.md").write_text(
        "---\nid: x\ndescription: d\ncapabilities: [없는.능력]\nverify: off\n---\n본문\n", encoding="utf-8"
    )
    rows, code = run_check(tmp_path)
    by = {(r.kind, r.name): r.status for r in rows}
    assert by[("workflow", "w")] == "ok" and by[("workflow", "x")] == "reject"
    assert code == 1


def test_main_prints_the_table_and_returns_the_exit_code(tmp_path, capsys):
    from slack_cli_agent.registry.__main__ import main

    _put(tmp_path / "sources", "ghost", _text(name="ghost", access=str(tmp_path / "없음")))
    code = main([str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 1 and "ghost" in out and "fail" in out
