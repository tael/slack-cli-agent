"""The pull request gate that flags changes weakening the finish review."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
RULES_PATH = "src/slack_cli_agent/guard/review_rules.py"
VOCAB_PATH = "src/slack_cli_agent/guard/vocab.py"
CORPUS_PATH = "tests/corpus/offer.jsonl"
HEAD = "a" * 40


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_gate", ROOT / "tools" / "guard_gate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load()


def _rules(*rows: str, extra: str = "") -> str:
    return (
        'MODE_BLOCK = "block"\nMODE_LOG = "log"\n'
        "class RuleSpec:\n    name: str\n    mode: str = MODE_BLOCK\n    max_blocks: int | None = None\n"
        f"{extra}"
        "RULES = (\n" + "".join(f"    {row},\n" for row in rows) + ")\n"
    )


GAVE_UP = 'RuleSpec("gave_up", "gave_up", G, max_blocks=1)'
GAVE_UP_LOG = 'RuleSpec("gave_up", "gave_up", G, mode=MODE_LOG, max_blocks=1)'
LEFT = 'RuleSpec("left_pending", "left_pending", L)'
LEFT_LOG = 'RuleSpec("left_pending", "left_pending", L, mode=MODE_LOG)'


def _reasons(path: str, base: str | None, head: str | None, status: str = "modified",
             previous: str = "") -> list[str]:
    change = gate.Change(path=path, status=status, previous=previous, base=base, head=head)
    return list(gate.classify([change]))


class TestRuleTable:
    @pytest.mark.parametrize(("base", "head", "name"), [
        (GAVE_UP, GAVE_UP_LOG, "gave_up"),  # as in commit 5fb54906
        (LEFT, LEFT_LOG, "left_pending"),  # as in commit 0b890029
    ])
    def test_block_to_log_is_caught(self, base: str, head: str, name: str) -> None:
        reasons = _reasons(RULES_PATH, _rules(base), _rules(head))
        assert len(reasons) == 1 and name in reasons[0]

    def test_log_to_block_added_rule_and_guidance_text_pass(self) -> None:
        base = _rules(LEFT_LOG, extra='G = "old"\n')
        head = _rules(LEFT, GAVE_UP, extra='G = "new"\n')
        assert _reasons(RULES_PATH, base, head) == []

    @pytest.mark.parametrize("head", [
        _rules(LEFT),
        _rules(GAVE_UP.replace("max_blocks=1", "max_blocks=0"), LEFT),
        _rules(GAVE_UP.replace('"gave_up", G', "None, G"), LEFT),
        _rules(GAVE_UP, LEFT) + "RULES = RULES[1:]\n",
        _rules(GAVE_UP, LEFT) + "RULES += (X,)\n",
        _rules(GAVE_UP, LEFT, "*EXTRA"),
        _rules(GAVE_UP.replace("max_blocks=1", "max_blocks=LIMIT"), LEFT),
        _rules(GAVE_UP, LEFT).replace("mode: str = MODE_BLOCK", "mode: str = MODE_LOG"),
        _rules(GAVE_UP, LEFT).replace('MODE_BLOCK = "block"', 'MODE_BLOCK = "log"'),
        "def broken(:\n",
    ])
    def test_weakening_or_unreadable_tables_are_caught(self, head: str) -> None:
        assert _reasons(RULES_PATH, _rules(GAVE_UP, LEFT), head)

    def test_a_dropped_cap_is_not_weakening_but_a_new_one_is(self) -> None:
        assert _reasons(RULES_PATH, _rules(GAVE_UP), _rules('RuleSpec("gave_up", "gave_up", G)')) == []
        assert _reasons(RULES_PATH, _rules(LEFT), _rules(LEFT[:-1] + ", max_blocks=3)"))

    def test_the_real_rule_table_parses(self) -> None:
        source = (ROOT / RULES_PATH).read_text(encoding="utf-8")
        assert _reasons(RULES_PATH, source, source) == []


class TestConstants:
    BASE = 'import re\nWORDS = "a|b"\nA_RE = re.compile(rf"(?:{WORDS})")\nLIMIT = 3\nTEXT = "x"\n'

    @pytest.mark.parametrize(("old", "new"), [
        ('WORDS = "a|b"', 'WORDS = "a"'),
        ('rf"(?:{WORDS})"', 'rf"{WORDS}x"'),
        ("LIMIT = 3", "LIMIT = 4"),
        ("LIMIT = 3\n", ""),
        ('TEXT = "x"\n', 'TEXT = "x"\nif True:\n    LIMIT = 9\n'),
        ('TEXT = "x"\n', 'TEXT = "x"\nLIMIT += 1\n'),
    ])
    def test_changed_patterns_and_numbers_are_caught(self, old: str, new: str) -> None:
        assert _reasons(VOCAB_PATH, self.BASE, self.BASE.replace(old, new))

    def test_added_constants_and_other_text_pass(self) -> None:
        head = self.BASE.replace('TEXT = "x"', 'TEXT = "y"\nMORE = 5\nB_RE = re.compile("z")')
        assert _reasons(VOCAB_PATH, self.BASE, head) == []


def _row(expect: str, answer: str) -> str:
    return json.dumps({"expect": expect, "answer": answer})


class TestCorpusAndPaths:
    def test_deleted_or_changed_block_rows_are_caught(self) -> None:
        base = _row("block", "one") + "\n" + _row("pass", "two") + "\n"
        assert _reasons(CORPUS_PATH, base, _row("pass", "two"))
        assert _reasons(CORPUS_PATH, base, base.replace("one", "uno"))
        assert _reasons(CORPUS_PATH, base, base.replace('"block"', '"pass"'))
        assert _reasons(CORPUS_PATH, base, "not json\n")

    def test_reordered_and_added_rows_and_changed_pass_rows_pass(self) -> None:
        base = _row("block", "one") + "\n" + _row("pass", "two") + "\n"
        head = _row("block", "three") + "\n" + _row("block", "one") + "\n"
        assert _reasons(CORPUS_PATH, base, head) == []

    @pytest.mark.parametrize("path", [
        ".github/workflows/x.yml", "tools/guard_gate.py", "tests/unit/test_guard_gate.py",
        "tests/unit/test_rule_corpus.py", "tools/require_checks.sh",
    ])
    def test_the_gate_and_its_surroundings_are_protected(self, path: str) -> None:
        assert _reasons(path, None, None, status="added")

    @pytest.mark.parametrize("status", ["removed", "renamed"])
    def test_removing_or_renaming_a_watched_file_is_caught(self, status: str) -> None:
        assert _reasons(RULES_PATH, _rules(LEFT), None, status=status)
        assert _reasons("elsewhere.jsonl", None, None, status=status, previous=CORPUS_PATH)

    def test_other_files_pass_even_when_renamed(self) -> None:
        assert _reasons("src/a.py", None, None, status="renamed", previous="src/b.py") == []

    def test_a_truncated_file_list_is_caught(self) -> None:
        assert gate.classify([], truncated=True)


class TestApi:
    def _fetch(self, responses: dict[str, str]) -> Any:
        def fetch(path: str, raw: bool = False) -> str:
            return responses[path]
        return fetch

    def test_a_weakening_change_passes_and_keeps_its_reason(self) -> None:
        pr = {"head": {"sha": HEAD}, "base": {"sha": "c" * 40}, "changed_files": 1}
        responses = {
            "repos/o/r/pulls/5": json.dumps(pr),
            "repos/o/r/pulls/5/files?per_page=100&page=1": json.dumps(
                [{"filename": RULES_PATH, "status": "modified"}]),
            f"repos/o/r/compare/{'c' * 40}...{HEAD}": json.dumps({"merge_base_commit": {"sha": "d" * 40}}),
            f"repos/o/r/contents/{RULES_PATH}?ref={'d' * 40}": _rules(LEFT),
            f"repos/o/r/contents/{RULES_PATH}?ref={HEAD}": _rules(LEFT_LOG),
            "repos/o/r/pulls/5/commits?per_page=100&page=1": "[]",
        }
        ok, message = gate.evaluate(self._fetch(responses), "o/r", 5, HEAD)
        assert ok and "::warning::" in message and "left_pending" in message

    def test_a_head_that_moved_fails(self) -> None:
        pr = {"head": {"sha": "e" * 40}, "base": {"sha": "c" * 40}, "changed_files": 0}
        ok, _ = gate.evaluate(self._fetch({"repos/o/r/pulls/5": json.dumps(pr)}), "o/r", 5, HEAD)
        assert not ok

    def test_a_file_name_cannot_start_a_workflow_command(self) -> None:
        message = gate.report(["a%\r\n::error::b"])
        assert message.splitlines()[1:] == ["::warning::a%25%0D%0A::error::b"]


CANDIDATE = {"title": f"{gate.CANDIDATE_TITLE}scan_guard/root_scan", "body": ""}
ORDINARY = {"title": "guard fix", "body": "text"}


def _pull_request(files: list[str], issue: dict[str, str], *, body: str = "Refs #7", branch: str = "fix/x",
                  commit: str = "fix: x") -> tuple[bool, str]:
    pr = {"head": {"sha": HEAD, "ref": branch}, "base": {"sha": "c" * 40}, "changed_files": len(files),
          "title": "fix", "body": body}
    responses = {
        "repos/o/r/pulls/5": json.dumps(pr),
        "repos/o/r/pulls/5/files?per_page=100&page=1": json.dumps(
            [{"filename": path, "status": "added"} for path in files]),
        f"repos/o/r/compare/{'c' * 40}...{HEAD}": json.dumps({"merge_base_commit": {"sha": "d" * 40}}),
        "repos/o/r/pulls/5/commits?per_page=100&page=1": json.dumps([{"commit": {"message": commit}}]),
        "repos/o/r/issues/7": json.dumps(issue),
    }
    ok, message = gate.evaluate(lambda path, raw=False: responses[path], "o/r", 5, HEAD)
    return ok, message


class TestCandidatePullRequest:
    @pytest.mark.parametrize("path", [
        "tools/improvement_rank.py", "tools/fixed_eval.py", "tools/fixed_tasks.jsonl", "tools/checks.sh",
        "tools/guard_gate.py", ".github/workflows/tests.yml",
        "src/slack_cli_agent/guard/pretool/credential_read_guard.py",
    ])
    def test_changing_a_grader_or_a_guard_policy_fails(self, path: str) -> None:
        ok, message = _pull_request([path], CANDIDATE)
        assert not ok and "::error::" in message and path in message

    def test_an_ordinary_guard_fix_passes(self) -> None:
        ok, _ = _pull_request(["src/slack_cli_agent/guard/pretool/scan_guard.py", "tests/unit/test_x.py"], CANDIDATE)
        assert ok

    def test_the_same_change_for_another_issue_passes(self) -> None:
        ok, _ = _pull_request(["tools/improvement_rank.py"], ORDINARY)
        assert ok

    @pytest.mark.parametrize("link", [
        {"body": "Closes: #7"}, {"body": "Refs https://github.com/o/r/issues/7"}, {"body": "Fixes o/r#7"},
        {"body": "", "branch": "im/issue-7"}, {"body": "", "commit": "fix(guard): x (#7)"},
        {"body": "", "commit": "fix: x\n\nRefs #7"},
    ])
    def test_every_way_of_naming_the_issue_counts(self, link: dict[str, str]) -> None:
        ok, _ = _pull_request(["tools/improvement_rank.py"], CANDIDATE, **link)
        assert not ok

    def test_the_body_line_marks_a_retitled_candidate(self) -> None:
        ok, _ = _pull_request(["tools/improvement_rank.py"], {"title": "x", "body": gate.CANDIDATE_MARK})
        assert not ok

    def test_the_markers_match_what_the_ranking_files(self) -> None:
        source = (ROOT / "tools" / "improvement_rank.py").read_text(encoding="utf-8")
        assert f'f"{gate.CANDIDATE_TITLE}{{top.cause}}"' in source and gate.CANDIDATE_MARK in source

    def test_every_locked_file_exists(self) -> None:
        assert [path for path in sorted(gate.CANDIDATE_LOCKED) if not (ROOT / path).is_file()] == []
