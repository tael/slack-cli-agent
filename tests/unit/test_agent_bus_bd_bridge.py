"""The bridge turns bus requests into bd issues once, links cited ids, and skips reports."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import agent_bus_bd_bridge as bridge

REQUEST = "100.000001 tester -> claude-code-sca: 위임 작업을 bd 로 남겨라 상세 설명"
CITING = "100.000002 tester -> claude-code-sca: sca-ab12 진행 부탁"
OWN = "100.000003 claude-code-sca -> tester: 처리 완료"
PREFIXED = "100.000004 tester -> claude-code-sca: [sca-sprint] 진행 보고"
OTHER = "100.000005 tester -> someone-else: 다른 수신자"
NO_TAG = "100.000006 U123: 태그 없는 글"
MULTI = "100.000007 tester -> claude-code, claude-code-sca: 둘에게 보낸 요청"


class FakeBd:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, cmd: list[str]) -> str:
        self.calls.append(cmd)
        if self.fail:
            raise OSError("bd 실패")
        return "sca-zz99\n" if cmd[0] == "create" else ""


def _run(text: str, bd: FakeBd, state: Path, dry_run: bool = False) -> list[str]:
    return bridge.run_bridge(text, bd, state, dry_run=dry_run, channel="CTEST")


def test_new_request_creates_one_labelled_issue(tmp_path: Path) -> None:
    bd = FakeBd()
    _run(REQUEST, bd, tmp_path / "s.json")
    assert len(bd.calls) == 1
    cmd = bd.calls[0]
    assert cmd[:2] == ["create", "위임 작업을 bd 로 남겨라 상세 설명"]
    assert "agent-bus" in cmd
    assert "100.000001" in cmd[cmd.index("-d") + 1]
    assert "p100000001" in cmd[cmd.index("-d") + 1]


def test_rerun_creates_no_duplicate(tmp_path: Path) -> None:
    bd = FakeBd()
    state = tmp_path / "s.json"
    _run(REQUEST, bd, state)
    second = _run(REQUEST, bd, state)
    assert len(bd.calls) == 1
    assert second == []
    assert json.loads(state.read_text())["100.000001"] == "sca-zz99"


def test_cited_id_gets_comment_only(tmp_path: Path) -> None:
    bd = FakeBd()
    _run(CITING, bd, tmp_path / "s.json")
    assert [c[:3] for c in bd.calls] == [["comments", "add", "sca-ab12"]]


def test_reports_and_other_recipients_are_ignored(tmp_path: Path) -> None:
    bd = FakeBd()
    _run("\n".join([OWN, PREFIXED, OTHER, NO_TAG, "garbage"]), bd, tmp_path / "s.json")
    assert bd.calls == []


def test_multiple_recipients_including_target_is_handled(tmp_path: Path) -> None:
    bd = FakeBd()
    _run(MULTI, bd, tmp_path / "s.json")
    assert len(bd.calls) == 1


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    bd = FakeBd()
    state = tmp_path / "s.json"
    lines = _run(REQUEST, bd, state, dry_run=True)
    assert bd.calls == []
    assert not state.exists()
    assert lines[0].startswith("[예행]")


def test_failed_bd_call_is_retried_next_run(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    lines = _run(REQUEST, FakeBd(fail=True), state)
    assert lines[0].startswith("[실패]")
    ok = FakeBd()
    _run(REQUEST, ok, state)
    assert len(ok.calls) == 1


def test_long_title_is_truncated() -> None:
    assert len(bridge.make_title("가" * 300)) == bridge.TITLE_MAX
