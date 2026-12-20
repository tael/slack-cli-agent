"""Order-sheet match: expected order spec against the values read off the order page.

Pure functions. The approval gate in plan_steps calls ``match_order`` before it
lets an ``--approved`` click through, so a click is refused when the shipping
address, amount, card, quantity or item on screen differs from what the owner
approved.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

#: Groups of strings that name one place (road-name and lot-number forms), in the bot state
#: directory. JSON: a list of lists of address strings. Real values live only there.
ADDRESS_ALIASES_FILENAME = "order-address-aliases.json"
#: Observed values file, written next to the step ledger.
OBSERVED_FILENAME = "order-observed.json"

SPEC_KEYS = ("item", "qty", "price", "price_tolerance", "address", "recipient", "request", "card")

_REGION_PREFIX = (
    ("서울특별시", "서울"),
    ("부산광역시", "부산"),
    ("대구광역시", "대구"),
    ("인천광역시", "인천"),
    ("광주광역시", "광주"),
    ("대전광역시", "대전"),
    ("울산광역시", "울산"),
    ("세종특별자치시", "세종"),
)
_DONG = re.compile(r"(?<![0-9가-힣-])(\d+)\s*동(?![가-힣])")
_HO = re.compile(r"(?<![0-9가-힣-])(\d+)\s*호(?![가-힣])")
_BRACKETS = re.compile(r"[(){}\[\],]")
#: A token ending like this is a building name, which the screen may omit.
_BUILDING_SUFFIX = ("아파트", "apt", "타워", "빌라", "맨션", "오피스텔", "빌리지", "하이츠")


def _squash(s: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(s)).split())


def normalize_address(s: str) -> str:
    """Address with brackets and commas as spaces, spaces squeezed, region long names short."""
    text = _BRACKETS.sub(" ", _squash(s)).lower()
    text = " ".join(text.split())
    for long, short in _REGION_PREFIX:
        if text.startswith(long):
            text = short + text[len(long):]
            break
    return text


def _split_unit(norm: str) -> tuple[str, str, str]:
    """(base address without building name, dong number, ho number)."""
    dong = _DONG.search(norm)
    ho = _HO.search(norm)
    rest = _HO.sub(" ", _DONG.sub(" ", norm))
    tokens = [t for t in rest.split() if not t.endswith(_BUILDING_SUFFIX)]
    return " ".join(tokens), dong.group(1) if dong else "", ho.group(1) if ho else ""


def address_match(expected: str, actual: str, aliases: Sequence[Sequence[str]] = ()) -> bool:
    """Same unit, same place: dong and ho equal, base equal or in one alias group."""
    base_e, dong_e, ho_e = _split_unit(normalize_address(expected))
    base_a, dong_a, ho_a = _split_unit(normalize_address(actual))
    if not base_e or not base_a or (dong_e, ho_e) != (dong_a, ho_a):
        return False
    if base_e == base_a:
        return True
    for group in aliases:
        bases = {_split_unit(normalize_address(g))[0] for g in group}
        if base_e in bases and base_a in bases:
            return True
    return False


def aliases_path(state_dir: str | None) -> Path | None:
    """The alias file of a bot state directory; None when the directory is unknown."""
    text = (state_dir or "").strip()
    return Path(text) / ADDRESS_ALIASES_FILENAME if text else None


def load_aliases(path: Path | None) -> list[list[str]]:
    """Alias groups from the settings file; no path, a missing or a malformed file is no aliases."""
    if path is None:
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [[str(x) for x in g] for g in raw if isinstance(g, list)]


def clean_spec(raw: Any) -> dict[str, Any]:
    """Known spec keys with non-empty values; empty when ``raw`` is not a mapping."""
    if not isinstance(raw, Mapping):
        return {}
    return {k: raw[k] for k in SPEC_KEYS if k in raw and raw[k] not in (None, "")}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    digits = re.sub(r"[^\d.]", "", _squash(value))
    try:
        return float(digits)
    except ValueError:
        return None


def _price_limits(base: float, tolerance: Any) -> tuple[float, float] | None:
    """Allowed (low, high) for a price, or None when the tolerance is unusable."""
    if tolerance in (None, ""):
        return float("-inf"), base
    if isinstance(tolerance, str) and tolerance.strip().endswith("%"):
        ratio = _number(tolerance)
        if ratio is None:
            return None
        return base * (1 - ratio / 100), base * (1 + ratio / 100)
    absolute = _number(tolerance)
    if absolute is None:
        return None
    return base - absolute, base + absolute


def match_order(
    spec: Mapping[str, Any],
    observed: Mapping[str, Any],
    aliases: Sequence[Sequence[str]] = (),
) -> tuple[bool, list[str]]:
    """(ok, reasons). Only fields present in ``spec`` are checked; reasons never echo
    address, recipient or card values."""
    reasons: list[str] = []
    for key in ("item", "qty", "card", "recipient", "request"):
        if key not in spec:
            continue
        if key not in observed:
            reasons.append(f"{key} 관측값이 없다")
        elif _squash(spec[key]) != _squash(observed[key]):
            reasons.append(f"{key} 불일치")
    if "address" in spec:
        if "address" not in observed:
            reasons.append("address 관측값이 없다")
        elif not address_match(str(spec["address"]), str(observed["address"]), aliases):
            reasons.append("address 불일치 (동·호수 또는 주소)")
    if "price" in spec:
        reasons.extend(_price_reasons(spec, observed))
    return not reasons, reasons


def _price_reasons(spec: Mapping[str, Any], observed: Mapping[str, Any]) -> list[str]:
    base = _number(spec["price"])
    if base is None:
        return ["price 기준가를 읽지 못했다"]
    seen = _number(observed.get("price"))
    if seen is None:
        return ["price 관측값이 없다"]
    limits = _price_limits(base, spec.get("price_tolerance"))
    if limits is None:
        return ["price_tolerance 를 읽지 못했다"]
    low, high = limits
    if seen > high or seen < low:
        return [f"price 허용 범위 밖 (기준 {base:g}, 관측 {seen:g})"]
    return []
