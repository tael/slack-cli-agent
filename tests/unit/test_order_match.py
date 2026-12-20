"""Order-sheet match and its link to the approval gate. Addresses are made up."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.guard import order_match, plan_steps
from slack_cli_agent.guard.order_match import address_match, match_order, normalize_address

ROAD = "서울특별시 가상구 가상로 12, 101동 202호 (가상마을아파트)"
LOT = "서울 가상구 가상동 345-6 101동 202호"
ALIASES = [["서울 가상구 가상로 12", "서울 가상구 가상동 345-6"]]

SPEC = {
    "item": "가상 상품 A", "qty": 2, "price": 10000, "price_tolerance": 500,
    "address": ROAD, "recipient": "가상수령", "request": "문 앞에 두기", "card": "가상카드 ****-1234",
}
SEEN = {**SPEC, "price": 10200, "address": "서울 가상구 가상로 12 101동 202호"}


def test_normalize_unifies_region_brackets_and_spaces() -> None:
    assert normalize_address("서울특별시  가상구, 가상로 12 (가상동)") == "서울 가상구 가상로 12 가상동"


def test_road_and_lot_forms_match_through_alias_table() -> None:
    assert address_match(ROAD, LOT, ALIASES)
    assert not address_match(ROAD, LOT, [])


def test_seoul_long_and_short_names_match() -> None:
    assert address_match("서울특별시 가상구 가상로 12 101동 202호", "서울 가상구 가상로 12 101동 202호")


def test_missing_building_name_passes() -> None:
    assert address_match(ROAD, "서울 가상구 가상로 12 101동 202호")


def test_ho_mismatch_is_rejected() -> None:
    assert not address_match(ROAD, "서울 가상구 가상로 12 101동 203호")
    assert not address_match(ROAD, "서울 가상구 가상로 12 102동 202호")


def test_matching_order_passes() -> None:
    assert match_order(SPEC, SEEN, ALIASES) == (True, [])


def test_recipient_mismatch_is_rejected() -> None:
    ok, reasons = match_order(SPEC, {**SEEN, "recipient": "다른사람"})
    assert not ok and reasons == ["recipient 불일치"]
    assert all("다른사람" not in r and "가상수령" not in r for r in reasons)


def test_request_item_and_qty_need_exact_match() -> None:
    assert not match_order(SPEC, {**SEEN, "request": "경비실에 맡기기"})[0]
    assert not match_order(SPEC, {**SEEN, "item": "가상 상품 B"})[0]
    assert not match_order(SPEC, {**SEEN, "qty": 3})[0]
    assert match_order(SPEC, {**SEEN, "item": " 가상  상품 A "})[0]


def test_price_inside_and_outside_absolute_tolerance() -> None:
    assert match_order(SPEC, {**SEEN, "price": 9500})[0]
    assert match_order(SPEC, {**SEEN, "price": 10500})[0]
    ok, reasons = match_order(SPEC, {**SEEN, "price": 10501})
    assert not ok and "price" in reasons[0]


def test_price_ratio_tolerance() -> None:
    spec = {**SPEC, "price_tolerance": "5%"}
    assert match_order(spec, {**SEEN, "price": "10,500원"})[0]
    assert not match_order(spec, {**SEEN, "price": 10600})[0]


def test_price_without_tolerance_passes_at_or_below_base() -> None:
    spec = {"price": 10000}
    assert match_order(spec, {"price": 10000})[0]
    assert match_order(spec, {"price": 9000})[0]
    assert not match_order(spec, {"price": 10001})[0]


def test_card_mismatch_is_rejected() -> None:
    ok, reasons = match_order(SPEC, {**SEEN, "card": "가상카드 ****-9999"})
    assert not ok and reasons == ["card 불일치"]


def test_missing_observed_field_is_rejected() -> None:
    seen = {k: v for k, v in SEEN.items() if k != "card"}
    assert match_order(SPEC, seen) == (False, ["card 관측값이 없다"])


def test_aliases_path_is_under_the_state_directory(tmp_path: Path) -> None:
    assert order_match.aliases_path(str(tmp_path)) == tmp_path / "order-address-aliases.json"
    assert order_match.aliases_path("") is None
    assert order_match.aliases_path(None) is None
    assert order_match.load_aliases(None) == []


def test_load_aliases_tolerates_missing_and_bad_files(tmp_path: Path) -> None:
    assert order_match.load_aliases(tmp_path / "none.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert order_match.load_aliases(bad) == []
    good = tmp_path / "good.json"
    good.write_text(json.dumps(ALIASES, ensure_ascii=False), encoding="utf-8")
    assert order_match.load_aliases(good) == ALIASES


def _approved_ledger(tmp_path: Path, hold_args: list[str]) -> tuple[Path, dict[str, object], dict[str, str]]:
    path = plan_steps.ledger_path(str(tmp_path / "s.jsonl"))
    env = {"TURN_ID": "C1:1.0", "TURN_TIER": "owner"}
    assert plan_steps.run_command(path, ["hold", *hold_args], env)[0] == 0
    env2 = {"TURN_ID": "C1:2.0", "TURN_TIER": "owner", "SCA_STATE_DIR": str(tmp_path)}
    assert plan_steps.run_command(path, ["approve"], env2)[0] == 0
    data: dict[str, object] = {
        "transcript_path": str(tmp_path / "s.jsonl"), "tool_name": "Bash",
        "tool_input": {"command": "node browser.mjs click --text 결제하기 --approved"},
    }
    return path, data, env2


@pytest.fixture
def aliases_file(tmp_path: Path) -> None:
    f = tmp_path / order_match.ADDRESS_ALIASES_FILENAME
    f.write_text(json.dumps(ALIASES, ensure_ascii=False), encoding="utf-8")


def test_hold_keeps_order_spec_on_step(tmp_path: Path) -> None:
    path, _, _ = _approved_ledger(tmp_path, ["--order", json.dumps(SPEC, ensure_ascii=False), "결제", "클릭"])
    ledger = plan_steps.read(path)
    assert ledger is not None and ledger["steps"][0]["order"]["qty"] == 2


def test_hold_rejects_bad_order_json(tmp_path: Path) -> None:
    path = plan_steps.ledger_path(str(tmp_path / "s.jsonl"))
    assert plan_steps.run_command(path, ["hold", "--order", "{", "결제"], {})[0] == 3
    assert plan_steps.run_command(path, ["hold", "결제", "--order"], {})[0] == 3


@pytest.mark.usefixtures("aliases_file")
def test_gate_passes_approved_click_when_observed_matches(tmp_path: Path) -> None:
    _, data, env = _approved_ledger(tmp_path, ["--order", json.dumps(SPEC, ensure_ascii=False), "결제"])
    (tmp_path / order_match.OBSERVED_FILENAME).write_text(json.dumps(SEEN, ensure_ascii=False), encoding="utf-8")
    assert plan_steps.gate(data, env) == ""


@pytest.mark.usefixtures("aliases_file")
def test_gate_denies_approved_click_on_mismatch_or_missing_observed(tmp_path: Path) -> None:
    _, data, env = _approved_ledger(tmp_path, ["--order", json.dumps(SPEC, ensure_ascii=False), "결제"])
    assert "관측값 파일" in plan_steps.gate(data, env)
    bad = {**SEEN, "address": "서울 가상구 가상로 12 101동 999호"}
    (tmp_path / order_match.OBSERVED_FILENAME).write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    reason = plan_steps.gate(data, env)
    assert "주문서 대조 실패" in reason and "address" in reason


def test_gate_without_order_spec_keeps_old_behavior(tmp_path: Path) -> None:
    _, data, env = _approved_ledger(tmp_path, ["결제", "클릭"])
    assert plan_steps.gate(data, env) == ""
