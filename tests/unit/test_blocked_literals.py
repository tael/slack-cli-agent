"""Checks that private strings are kept out of the public repository.

Sample secrets are assembled at run time so this file does not contain a match
for the rules it tests.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_blocked_literals import (  # noqa: E402 - tools dir is put on sys.path above
    BASELINE,
    GENERIC_RULES,
    added_lines,
    compare,
    load,
    load_local_rules,
    measure_tree,
    scan_line,
    tightened,
)

SLACK_PREFIX = "xo" + "xb-"
HOME_PREFIX = "/Us" + "ers/"


def _rules(line: str) -> set[str]:
    return set(scan_line(line, GENERIC_RULES))


@pytest.mark.slow
def test_repo_matches_the_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    problems = compare(measure_tree(REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (f'TOKEN = "{SLACK_PREFIX}1234567890-abcdefghij"', "token"),
        ("key = " + "AK" + "IA" + "ABCDEFGHIJKLMNOP", "token"),
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "token"),
        (f"path = {HOME_PREFIX}someone/Projects/x", "home_path"),
        ("path = /ho" + "me/alice/work", "home_path"),
        ("mail = alice" + "@corp-internal.co.kr", "email"),
        ("owner U0" + "ACANBHY3U asked", "slack_id"),
    ],
)
def test_a_generic_pattern_is_flagged(line: str, rule: str) -> None:
    assert rule in _rules(line)


@pytest.mark.parametrize(
    "line",
    [
        f"work = {HOME_PREFIX}Shared/slack-cli-agent",
        "runner = /ho" + "me/runner/work",
        "mail = a@example.com and b@example.invalid",
        "git config user.email 12345+bot@users.noreply.github.com",
        "channel C0" + "EXAMPLE01",
        "channel C0" + "123456789",
        "plain sentence about a token budget",
    ],
)
def test_a_placeholder_or_public_value_is_not_flagged(line: str) -> None:
    assert _rules(line) == set()


def test_local_literals_are_read_from_a_file_outside_the_repo(tmp_path: Path) -> None:
    listing = tmp_path / "blocked.txt"
    listing.write_text("# comment\n\nAcme-Internal\nre:corp-[0-9]{3}\n", encoding="utf-8")
    rules = load_local_rules(listing)
    assert scan_line("see acme-internal wiki", rules)
    assert scan_line("host corp-123.local", rules)
    assert not scan_line("corp-12 and nothing", rules)


def test_a_local_match_never_echoes_the_private_value(tmp_path: Path) -> None:
    listing = tmp_path / "blocked.txt"
    listing.write_text("Acme-Internal\n", encoding="utf-8")
    (label,) = scan_line("Acme-Internal", load_local_rules(listing))
    assert "acme" not in label.lower()


def test_an_unreadable_list_is_an_error_not_an_empty_list(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        load_local_rules(tmp_path / "missing.txt")


def test_added_lines_come_only_from_the_added_side_of_a_diff() -> None:
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +5,2 @@\n"
        "-removed\n+added one\n+added two\n"
        "diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -0,0 +1 @@\n+new file line\n"
    )
    assert added_lines(diff) == [("x.py", 5, "added one"), ("x.py", 6, "added two"), ("y.py", 1, "new file line")]


def test_a_new_hit_beyond_the_baseline_is_flagged() -> None:
    assert compare({"a.py|email": 2}, {"a.py|email": 1})
    assert compare({"b.py|email": 1}, {})
    assert compare({"a.py|email": 1}, {"a.py|email": 1}) == []


def test_a_baseline_entry_above_the_measured_count_asks_to_tighten() -> None:
    assert compare({}, {"a.py|email": 1})
    assert tightened({"a.py|email": 1}, {"a.py|email": 3, "gone.py|email": 1}) == {"a.py|email": 1}


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *identity, *args], cwd=repo, check=True, timeout=60)


def _staged_run(repo: Path, listing: Path | None) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, str(REPO_ROOT / "tools" / "check_blocked_literals.py"), "--staged"]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(repo)}
    if listing is not None:
        env["SCA_BLOCKED_LITERALS_FILE"] = str(listing)
    return subprocess.run(argv, cwd=repo, env=env, capture_output=True, text=True, check=False, timeout=60)


@pytest.mark.slow
def test_the_staged_check_blocks_a_local_literal_and_stays_silent_about_it(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    listing = tmp_path / "blocked.txt"
    listing.write_text("Acme-Internal\n", encoding="utf-8")
    (repo / "a.txt").write_text("fine\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    assert _staged_run(repo, listing).returncode == 0
    (repo / "a.txt").write_text("fine\nmentions Acme-Internal here\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    done = _staged_run(repo, listing)
    assert done.returncode == 1
    assert "a.txt:2" in done.stdout
    assert "acme" not in (done.stdout + done.stderr).lower()


@pytest.mark.slow
def test_the_staged_check_ignores_removed_and_untouched_lines(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    listing = tmp_path / "blocked.txt"
    listing.write_text("Acme-Internal\n", encoding="utf-8")
    (repo / "a.txt").write_text("Acme-Internal\nkeep\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "x")
    (repo / "a.txt").write_text("keep\nmore\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    assert _staged_run(repo, listing).returncode == 0


@pytest.mark.slow
def test_the_staged_check_applies_generic_rules_without_a_list(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text(f"x = {HOME_PREFIX}someone/p\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    done = _staged_run(repo, None)
    assert done.returncode == 1
    assert "home_path" in done.stdout


def test_a_configured_but_missing_list_fails_the_check(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("fine\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    assert _staged_run(repo, tmp_path / "missing.txt").returncode == 2


def test_a_tree_that_is_not_a_repository_is_scanned_by_walking_it(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.txt").write_text(f"x = {HOME_PREFIX}someone/p\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "b.txt").write_text(f"x = {HOME_PREFIX}someone/p\n", encoding="utf-8")
    assert measure_tree(tmp_path) == {"pkg/a.txt|home_path": 1}


def test_an_added_line_that_starts_with_two_pluses_is_still_scanned() -> None:
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1,2 @@\n+++ shaped like a header\n+second\n"
    assert added_lines(diff) == [("x.py", 1, "++ shaped like a header"), ("x.py", 2, "second")]


def test_an_invalid_regex_in_the_list_fails_without_echoing_it(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    listing = tmp_path / "blocked.txt"
    listing.write_text("re:secret-(unclosed\n", encoding="utf-8")
    (repo / "a.txt").write_text("fine\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    done = _staged_run(repo, listing)
    assert done.returncode == 2
    assert "secret" not in done.stdout + done.stderr
    assert "1" in done.stderr


@pytest.mark.slow
def test_the_staged_check_sees_a_renamed_file_with_new_content(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    listing = tmp_path / "blocked.txt"
    listing.write_text("Acme-Internal\n", encoding="utf-8")
    (repo / "a.txt").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "x")
    _git(repo, "mv", "a.txt", "dir with space.txt")
    (repo / "dir with space.txt").write_text("one\ntwo\nthree\nfour\nAcme-Internal\n", encoding="utf-8")
    _git(repo, "add", "-A")
    done = _staged_run(repo, listing)
    assert done.returncode == 1
    assert "dir with space.txt:5" in done.stdout


@pytest.mark.slow
def test_the_staged_check_sees_a_file_replaced_by_a_symlink_target_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    listing = tmp_path / "blocked.txt"
    listing.write_text("Acme-Internal\n", encoding="utf-8")
    (repo / "a.txt").write_text("plain\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "x")
    (repo / "a.txt").unlink()
    (repo / "a.txt").symlink_to("Acme-Internal")
    _git(repo, "add", "a.txt")
    assert _staged_run(repo, listing).returncode == 1
