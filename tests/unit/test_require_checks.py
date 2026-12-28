"""The gate that decides whether a commit may be deployed.

The deploy no longer runs the suite on the ops tree; it asks GitHub whether the
checks main requires came out green on that commit. A gate that passes a commit
whose checks never ran looks exactly like a gate that passed a green one, so
each verdict is exercised against a fake ``gh``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "require_checks.sh"
REQUIRED = ["lint", "unit (3.11)", "unit (3.14)"]

# The fake gh runs the real jq filter the gate passes to gh -q.
pytestmark = [pytest.mark.skipif(shutil.which("jq") is None, reason="jq 가 없다"), pytest.mark.slow]


# Serves check runs as GitHub does: filtered by check_name, then cut to one page of 30 by default.
FAKE_GH = """\
import json, subprocess, sys

endpoint, args = sys.argv[2], sys.argv[3:]
payload = json.load(open({payload!r}))
if endpoint.endswith("/protection"):
    body = payload["protection"]
elif endpoint.endswith("/check-runs"):
    fields = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-f")
    runs = [r for r in payload["runs"] if fields.get("check_name", r["name"]) == r["name"]]
    body = {{"total_count": len(runs), "check_runs": runs[: int(fields.get("per_page", 30))]}}
else:
    sys.exit("unexpected endpoint: " + endpoint)
query = args[args.index("-q") + 1]
sys.exit(subprocess.run(["jq", "-r", query], input=json.dumps(body), text=True, timeout=30).returncode)
"""


def write_fake_gh(directory: Path, check_runs: list[dict[str, object]], required: list[str] = REQUIRED) -> Path:
    payload = directory / "payload.json"
    protection = {"required_status_checks": {"contexts": required}}
    payload.write_text(json.dumps({"protection": protection, "runs": check_runs}), encoding="utf-8")
    fake = directory / "gh"
    fake.write_text("#!/usr/bin/env python3\n" + FAKE_GH.format(payload=str(payload)), encoding="utf-8")
    fake.chmod(0o755)
    return fake


def run_gate(
    tmp_path: Path, check_runs: list[dict[str, object]], required: list[str] = REQUIRED,
) -> subprocess.CompletedProcess[str]:
    write_fake_gh(tmp_path, check_runs, required)
    return subprocess.run(
        ["bash", str(SCRIPT), "abc1234"],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(tmp_path)},
    )


def green_runs() -> list[dict[str, object]]:
    return [{"name": name, "conclusion": "success", "started_at": "2026-01-01T00:00:00Z"} for name in REQUIRED]


def test_all_required_checks_green_passes(tmp_path: Path) -> None:
    done = run_gate(tmp_path, green_runs())
    assert done.returncode == 0, done.stdout + done.stderr
    assert "통과" in done.stdout


def test_the_pull_request_only_check_is_not_asked_of_a_main_commit(tmp_path: Path) -> None:
    done = run_gate(tmp_path, green_runs(), [*REQUIRED, "guard-gate"])
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_failed_required_check_blocks(tmp_path: Path) -> None:
    runs = green_runs()
    runs[1]["conclusion"] = "failure"
    done = run_gate(tmp_path, runs)
    assert done.returncode != 0
    assert "unit (3.11)=failure" in done.stdout


def test_a_check_that_never_ran_blocks(tmp_path: Path) -> None:
    done = run_gate(tmp_path, green_runs()[:2])
    assert done.returncode != 0
    assert "unit (3.14)=없음" in done.stdout


def test_a_check_still_running_blocks(tmp_path: Path) -> None:
    runs = green_runs()
    runs[0]["conclusion"] = None
    done = run_gate(tmp_path, runs)
    assert done.returncode != 0
    assert "lint=pending" in done.stdout


def test_the_latest_attempt_decides(tmp_path: Path) -> None:
    runs = green_runs()
    runs.append({"name": "lint", "conclusion": "failure", "started_at": "2025-01-01T00:00:00Z"})
    done = run_gate(tmp_path, runs)
    assert done.returncode == 0, done.stdout + done.stderr


def test_an_earlier_green_does_not_mask_a_later_failure(tmp_path: Path) -> None:
    runs = green_runs()
    runs.append({"name": "lint", "conclusion": "failure", "started_at": "2027-01-01T00:00:00Z"})
    done = run_gate(tmp_path, runs)
    assert done.returncode != 0
    assert "lint=failure" in done.stdout


def other_workflow_runs(count: int) -> list[dict[str, object]]:
    return [{"name": "notify", "conclusion": "success", "started_at": "2026-01-02T00:00:00Z"} for _ in range(count)]


def test_required_checks_beyond_the_first_page_pass(tmp_path: Path) -> None:
    done = run_gate(tmp_path, other_workflow_runs(120) + green_runs())
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(("conclusion", "verdict"), [("failure", "failure"), (None, "pending")])
def test_a_required_check_beyond_the_first_page_still_blocks(
    tmp_path: Path, conclusion: str | None, verdict: str
) -> None:
    runs = green_runs()
    runs[0]["conclusion"] = conclusion
    done = run_gate(tmp_path, other_workflow_runs(120) + runs)
    assert done.returncode != 0
    assert f"lint={verdict}" in done.stdout


def test_deploy_script_calls_this_gate_and_no_longer_runs_the_suite() -> None:
    body = (Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    assert "tools/require_checks.sh" in body
    assert "pytest" not in body
