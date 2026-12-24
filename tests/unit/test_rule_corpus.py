"""Every sentence in tests/corpus/<rule>.jsonl against its rule.

Each line is `{"expect": "block"|"pass", "answer", "context", "origin"}`.
`origin` is the bot the sample was taken from, or "synthetic" for a rule
that has not blocked a real answer yet. `context` holds the `Turn` fields the
rule needs, plus `env` (environment the rule reads) and `retired_names`
(written to the state directory's retired_names.txt).

tests/corpus/model/ holds the model judges' verdicts (verify, left_model).
Code cannot replay those, so only their shape is checked here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import finish_review, review_rules
from slack_cli_agent.guard.finish_review import ToolCall, Turn

CORPUS = Path(__file__).resolve().parent.parent / "corpus"
MIN_SAMPLES = 3
_TURN_KEYS = {
    "user_prompt", "is_owner_turn", "is_advisor_channel", "is_code_first_channel", "is_full_authority",
    "advisor_model_hint", "knowledge", "pending_ledger", "tool_calls", "state_dir",
}
_ENV_KEYS = ("OWNER_NAME", finish_review.STATE_DIR_ENV)


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _cases() -> list[Any]:
    cases = []
    for path in sorted(CORPUS.glob("*.jsonl")):
        for index, row in enumerate(_rows(path)):
            cases.append(pytest.param(path.stem, row, id=f"{path.stem}-{index}-{row['expect']}"))
    return cases


def _turn(row: dict[str, Any]) -> Turn:
    context = {k: v for k, v in row["context"].items() if k not in ("env", "retired_names")}
    unknown = set(context) - _TURN_KEYS
    assert not unknown, f"모르는 context 키: {unknown}"
    if "tool_calls" in context:
        context["tool_calls"] = tuple(ToolCall(**call) for call in context["tool_calls"])
    if "pending_ledger" in context:
        context["pending_ledger"] = tuple(context["pending_ledger"])
    return Turn(answer=row["answer"], **context)


@pytest.mark.parametrize(("rule", "row"), _cases())
def test_corpus_sentence_gets_its_expected_verdict(rule, row, monkeypatch, tmp_path):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in (row["context"].get("env") or {}).items():
        monkeypatch.setenv(key, value)
    if row["context"].get("retired_names"):
        (tmp_path / finish_review.RETIRED_NAMES_FILE).write_text(
            "\n".join(row["context"]["retired_names"]), encoding="utf-8",
        )
        monkeypatch.setenv(finish_review.STATE_DIR_ENV, str(tmp_path))
    check = finish_review.default_registry.rules()[rule].check

    hit = check(_turn(row))

    assert bool(hit) == (row["expect"] == "block"), f"{row['answer'][:80]} -> {hit!r}"


#: Rules the model judges in production; their corpus is under model/.
_MODEL_RULES = {p.stem for p in (CORPUS / "model").glob("*.jsonl")}


@pytest.mark.parametrize(
    "spec", [s for s in review_rules.RULES if s.check and s.name not in _MODEL_RULES], ids=lambda s: s.name,
)
def test_every_table_rule_has_block_and_pass_samples(spec):
    rows = _rows(CORPUS / f"{spec.name}.jsonl")

    assert sum(r["expect"] == "block" for r in rows) >= MIN_SAMPLES
    assert sum(r["expect"] == "pass" for r in rows) >= MIN_SAMPLES


def test_corpus_files_name_table_rules():
    names = {s.name for s in review_rules.RULES}
    files = {p.stem for p in CORPUS.glob("*.jsonl")} | {p.stem for p in (CORPUS / "model").glob("*.jsonl")}

    assert files <= names


@pytest.mark.parametrize("path", sorted((CORPUS / "model").glob("*.jsonl")), ids=lambda p: p.stem)
def test_model_verdict_corpus_shape(path):
    rows = _rows(path)

    assert all(r["expect"] in ("block", "pass") and r["answer"].strip() for r in rows)
    assert sum(r["expect"] == "block" for r in rows) >= MIN_SAMPLES
    assert sum(r["expect"] == "pass" for r in rows) >= MIN_SAMPLES
