from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.registry.workflows import (
    WorkflowError,
    load_workflows,
    parse_workflow,
    render_workflow_block,
    resume_decision,
)


def _wf(**over: str) -> str:
    fields = {
        "id": "web-lookup",
        "description": "날씨·시세 같은 단순 조회. 코드 수정에는 쓰지 않는다",
        "capabilities": "[web.search, web.fetch]",
        "model": "sonnet",
        "effort": "medium",
        "verify": "standard",
    }
    fields.update(over)
    lines = [f"{k}: {v}" for k, v in fields.items() if v != "<없음>"]
    return "---\n" + "\n".join(lines) + "\n---\n1. 검색한다\n2. 출처를 붙인다\n"


def _src(root: Path, name: str, caps: str, enabled: str = "true") -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SOURCE.md").write_text(
        f"---\nname: {name}\ndescription: d\naccess: builtin:X\nkind: read\ncapabilities: {caps}\n"
        f"enabled: {enabled}\n---\n",
        encoding="utf-8",
    )


def _put(root: Path, id_: str, text: str) -> None:
    d = root / id_
    d.mkdir(parents=True, exist_ok=True)
    (d / "WORKFLOW.md").write_text(text, encoding="utf-8")


KNOWN = frozenset({"web.search", "web.fetch", "local.files"})


def test_a_normal_workflow_is_read():
    w = parse_workflow(_wf(), "web-lookup", Path("p"), KNOWN)
    assert (w.id, w.model, w.effort, w.verify) == ("web-lookup", "sonnet", "medium", "standard")
    assert w.capabilities == ("web.search", "web.fetch")
    assert w.body.startswith("1. 검색한다")


def test_model_effort_is_optional():
    w = parse_workflow(_wf(model="<없음>", effort="<없음>"), "web-lookup", Path("p"), KNOWN)
    assert (w.model, w.effort) == ("", "")


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"id": "other"}, "디렉터리 이름"),
        ({"id": "다른"}, "id 형식"),
        ({"id": "<없음>"}, "id"),
        ({"description": "<없음>"}, "description"),
        ({"capabilities": "<없음>"}, "capabilities"),
        ({"capabilities": "[web.search, nope.x]"}, "레지스트리에 없는 능력: nope.x"),
        ({"effort": "huge"}, "effort"),
        ({"verify": "<없음>"}, "verify"),
        ({"verify": "maybe"}, "verify"),
        ({"model": "[a]"}, "model"),
        ({"typo": "1"}, "알 수 없는 키"),
    ],
)
def test_invalid_workflow_is_rejected_with_reason(over, reason):
    with pytest.raises(WorkflowError, match=reason):
        parse_workflow(_wf(**over), "web-lookup", Path("p"), KNOWN)


def test_rejects_if_body_is_empty():
    text = _wf().split("---\n")[1]
    with pytest.raises(WorkflowError, match="본문"):
        parse_workflow(f"---\n{text}---\n\n", "web-lookup", Path("p"), KNOWN)


def test_allows_empty_capabilities():
    w = parse_workflow(_wf(capabilities="[]"), "web-lookup", Path("p"), KNOWN)
    assert w.capabilities == ()


def test_rejects_only_invalid_items_and_loads_rest_in_enabled_state(tmp_path):
    _src(tmp_path / "s", "web", "[web.search, web.fetch]")
    _put(tmp_path / "w", "web-lookup", _wf())
    _put(tmp_path / "w", "bad", _wf(id="bad", capabilities="[ghost.cap]"))
    (tmp_path / "w" / "empty").mkdir()
    reg = load_workflows(tmp_path / "w", tmp_path / "s")
    assert reg.enabled and reg.reason == ""
    assert set(reg.workflows) == {"web-lookup"}
    assert {r.name for r in reg.rejected} == {"bad", "empty"}


def test_whole_source_registry_error_turns_off_whole_workflow(tmp_path):
    _put(tmp_path / "w", "web-lookup", _wf())
    reg = load_workflows(tmp_path / "w", tmp_path / "없는소스")
    assert not reg.enabled and "소스" in reg.reason and not reg.workflows


def test_missing_workflows_root_turns_off_the_whole(tmp_path):
    _src(tmp_path / "s", "web", "[web.search]")
    reg = load_workflows(tmp_path / "없음", tmp_path / "s")
    assert not reg.enabled and "workflows" in reg.reason


def test_a_disabled_source_capability_is_registered_but_marked_unusable(tmp_path):
    _src(tmp_path / "s", "web", "[web.search, web.fetch]", enabled="false")
    _put(tmp_path / "w", "web-lookup", _wf())
    reg = load_workflows(tmp_path / "w", tmp_path / "s")
    assert "web-lookup" in reg.workflows
    assert reg.unavailable_capabilities("web-lookup") == ("web.search", "web.fetch")
    assert reg.unavailable_capabilities("없음") == ()


def test_with_an_enabled_source_it_is_not_unavailable(tmp_path):
    _src(tmp_path / "s", "web", "[web.search, web.fetch]")
    _src(tmp_path / "s", "off", "[web.search]", enabled="false")
    _put(tmp_path / "w", "web-lookup", _wf())
    reg = load_workflows(tmp_path / "w", tmp_path / "s")
    assert reg.unavailable_capabilities("web-lookup") == ()



def test_the_render_block_holds_id_summary_capability_and_body_path():
    w = parse_workflow(_wf(), "web-lookup", Path("/x/workflows/web-lookup/WORKFLOW.md"), KNOWN)
    block = render_workflow_block(w)
    lines = block.splitlines()
    assert lines[0] == "[workflow] web-lookup"
    assert "단순 조회" in lines[1]
    assert "web.search, web.fetch" in block
    assert "/x/workflows/web-lookup/WORKFLOW.md" in block
    assert "1. 검색한다" not in block
    assert len(lines) <= 4


def test_render_truncates_a_long_summary():
    w = parse_workflow(_wf(description="가" * 500), "web-lookup", Path("p"), KNOWN)
    assert len(render_workflow_block(w).splitlines()[1]) <= 130


def test_the_render_result_is_a_pure_string_attachable_under_the_request_header_title():
    w = parse_workflow(_wf(), "web-lookup", Path("p"), KNOWN)
    assert render_workflow_block(w) == render_workflow_block(w)
    assert "**" not in render_workflow_block(w)



def _reg(tmp_path):
    _src(tmp_path / "s", "web", "[web.search, web.fetch]")
    _src(tmp_path / "s", "loc", "[local.files]")
    _put(tmp_path / "w", "web-lookup", _wf())
    _put(tmp_path / "w", "deep", _wf(id="deep", capabilities="[web.search, web.fetch, local.files]"))
    _put(tmp_path / "w", "files", _wf(id="files", capabilities="[local.files]"))
    return load_workflows(tmp_path / "w", tmp_path / "s")


def test_first_turn_is_the_routing_result_as_is(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="", routed="web-lookup")
    assert d is not None
    assert (d.workflow_id, d.capabilities, d.widened) == ("web-lookup", ("web.search", "web.fetch"), False)


def test_widens_when_routed_to_wider_workflow_on_resumption_turn(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="web-lookup", routed="deep")
    assert d is not None
    assert d.workflow_id == "deep" and d.widened
    assert set(d.capabilities) == {"web.search", "web.fetch", "local.files"}


def test_does_not_narrow_when_routed_to_narrower_workflow_on_resumption_turn(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="deep", routed="web-lookup")
    assert d is not None
    assert d.workflow_id == "deep" and not d.widened
    assert set(d.capabilities) == {"web.search", "web.fetch", "local.files"}


def test_union_if_not_mutually_containing_and_id_is_routing_side(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="web-lookup", routed="files")
    assert d is not None
    assert d.workflow_id == "files" and d.widened
    assert set(d.capabilities) == {"web.search", "web.fetch", "local.files"}


def test_same_workflow_means_no_change(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="deep", routed="deep")
    assert d is not None
    assert d.workflow_id == "deep" and not d.widened


def test_opened_workflow_gone_uses_only_routing_result(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="삭제됨", routed="files")
    assert d is not None
    assert d.workflow_id == "files" and d.capabilities == ("local.files",) and not d.widened


def test_without_a_routing_result_the_open_workflow_is_kept(tmp_path):
    d = resume_decision(_reg(tmp_path), opened="deep", routed="")
    assert d is not None
    assert d.workflow_id == "deep"


def test_if_neither_is_known_it_is_none(tmp_path):
    assert resume_decision(_reg(tmp_path), opened="x", routed="y") is None
    assert resume_decision(_reg(tmp_path), opened="", routed="") is None


def test_a_disabled_registry_is_none(tmp_path):
    reg = load_workflows(tmp_path / "없음", tmp_path / "없음2")
    assert resume_decision(reg, opened="a", routed="b") is None



def test_workflows_enabled_default_is_off_and_override_turns_it_on():
    assert RuntimeSettings().workflows_enabled is False
    assert RuntimeSettings().override({"workflows_enabled": True}).workflows_enabled is True


def test_a_disabled_registry_is_none_even_with_workflow_present(tmp_path):
    from dataclasses import replace

    live = _reg(tmp_path)
    off = replace(live, enabled=False, reason="x")
    assert resume_decision(off, opened="deep", routed="deep") is None
