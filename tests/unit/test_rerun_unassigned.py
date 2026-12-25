"""The workflow that re-runs a tests run whose macOS jobs never got a runner.

A job GitHub never found a runner for ends cancelled while the run as a whole
ends failure, so both run conclusions are looked at.
A cancelled job means two different things here: GitHub gave up finding a
runner, or the concurrency group cancelled a superseded run. Only the first is
re-run; re-running the second would cancel the newer run in turn. Each verdict
is exercised against a fake ``gh`` that serves recorded API payloads.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "rerun_unassigned.sh"
WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "rerun-unassigned.yml"
RUN_ID = 500
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
SUPERSEDED = "Canceling since a higher priority waiting request for tests-refs/pull/9/merge exists"
CAPACITY = "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."

pytestmark = [pytest.mark.skipif(shutil.which("jq") is None, reason="jq 가 없다"), pytest.mark.slow]


def job(job_id: int, conclusion: str, name: str = "unit (3.11)") -> dict[str, object]:
    return {"id": job_id, "name": name, "conclusion": conclusion}


def write_fake_gh(
    directory: Path,
    *,
    run: dict[str, object],
    jobs: list[dict[str, object]],
    annotations: dict[int, list[str]],
    latest_id: int,
    logs: dict[int, str] | None = None,
    open_issues: list[dict[str, object]] | None = None,
    failures: dict[str, int] | None = None,
    status: str = "Not Found (HTTP 404)",
) -> Path:
    payloads = {
        "run": run,
        "jobs": {"jobs": jobs},
        "latest": {"workflow_runs": [{"id": latest_id}]},
        "issues": open_issues or [],
    }
    for job_id, messages in annotations.items():
        payloads[f"ann-{job_id}"] = [{"message": message} for message in messages]
    for job_id, text in (logs or {}).items():
        (directory / f"log-{job_id}.txt").write_text(text, encoding="utf-8")
    for key, value in payloads.items():
        (directory / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")
    for lookup, count in (failures or {}).items():
        (directory / f"fail-{lookup}").write_text(str(count), encoding="utf-8")
    fake_sleep = directory / "sleep"
    fake_sleep.write_text(f'#!/usr/bin/env bash\necho "$1" >> "{directory}/sleeps"\n', encoding="utf-8")
    fake_sleep.chmod(0o755)
    fake = directory / "gh"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'dir="{directory}"\n'
        'fail() {\n'
        '  left="$(cat "$dir/fail-$1" 2>/dev/null || echo 0)"\n'
        '  [ "$left" -gt 0 ] || return 0\n'
        '  echo $((left - 1)) > "$dir/fail-$1"\n'
        '  echo \'{"message":"error body"}\'\n'
        f'  echo "gh: {status}" >&2\n'
        '  exit 1\n'
        '}\n'
        'if [ "$1" = run ]; then echo "$*" >> "$dir/calls"; fail rerun; exit 0; fi\n'
        'if [ "$1 $2" = "issue list" ]; then echo "$*" >> "$dir/calls"; fail issues; '
        'cat "$dir/issues.json"; exit 0; fi\n'
        'if [ "$1 $2" = "issue create" ]; then echo "$*" >> "$dir/calls"; fail create; exit 0; fi\n'
        '[ "$1" = api ] || { echo "unexpected: $*" >> "$dir/calls"; exit 1; }\n'
        'echo "api $2" >> "$dir/calls"\n'
        'case "$2" in\n'
        f'  */actions/runs/{RUN_ID}) fail run; cat "$dir/run.json" ;;\n'
        f'  */actions/runs/{RUN_ID}/jobs*) fail jobs; cat "$dir/jobs.json" ;;\n'
        '  */check-runs/*/annotations) fail annotations; '
        'id="${2%/annotations}"; id="${id##*/}"; cat "$dir/ann-$id.json" ;;\n'
        '  */actions/jobs/*/logs) fail logs; id="${2%/logs}"; id="${id##*/}"; cat "$dir/log-$id.txt" ;;\n'
        '  */workflows/*/runs\\?*) cat "$dir/latest.json" ;;\n'
        '  *) echo "unexpected endpoint: $2" >&2; exit 1 ;;\n'
        'esac\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def run_script(tmp_path: Path, **fake: object) -> tuple[subprocess.CompletedProcess[str], str]:
    summary = fake.pop("summary", None)
    event = fake.pop("event_payload", None)
    if event is not None:
        (tmp_path / "event.json").write_text(json.dumps(event), encoding="utf-8")
    write_fake_gh(tmp_path, **fake)  # type: ignore[arg-type]
    result = subprocess.run(
        ["bash", str(SCRIPT), str(RUN_ID)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "HOME": str(tmp_path),
            **({"GITHUB_STEP_SUMMARY": str(summary)} if summary else {}),
            **({"GITHUB_EVENT_PATH": str(tmp_path / "event.json")} if event is not None else {}),
        },
    )
    calls = tmp_path / "calls"
    return result, calls.read_text(encoding="utf-8") if calls.exists() else ""


TS = "unit (3.15.3)\t시험과 커버리지\t2026-12-25T07:49:43.96Z "
OVER = (
    "test call took 10.55s, over the 5.00s budget for tests not marked slow "
    "(budget 1.0s x load factor 5.00). Make it faster (fake the clock)."
)


def pytest_log(*failures: str, summary: str) -> str:
    lines = [f"{TS}FAILED tests/unit/{name}" for name in failures]
    return "\n".join([f"{TS}=== short test summary info ===", *lines, f"{TS}{summary} in 130.57s"])


def over_budget_run(log: str, **run_overrides: object) -> dict[str, object]:
    return {
        "run": a_run(event="push", head_branch="main", **run_overrides),
        "jobs": [job(1, "success", "lint"), job(2, "failure"), job(3, "failure", "all-green")],
        "annotations": {},
        "latest_id": RUN_ID,
        "logs": {2: log},
    }


def a_run(**overrides: object) -> dict[str, object]:
    run: dict[str, object] = {
        "id": RUN_ID,
        "run_attempt": 1,
        "conclusion": "failure",
        "event": "pull_request",
        "head_branch": "fix/a b",
        "workflow_id": 77,
    }
    run.update(overrides)
    return run


def starved(**run_overrides: object) -> dict[str, object]:
    return {
        "run": a_run(**run_overrides),
        "jobs": [job(1, "success", "lint"), job(2, "cancelled"), job(3, "success", "unit (3.14)")],
        "annotations": {2: [CAPACITY, NO_RUNNER]},
        "latest_id": RUN_ID,
    }


def test_a_job_that_never_got_a_runner_is_rerun(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved())
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"run rerun {RUN_ID} --failed" in calls


def test_a_run_that_github_marked_cancelled_is_rerun_too(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(conclusion="cancelled"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"run rerun {RUN_ID} --failed" in calls


def test_the_latest_run_lookup_encodes_the_branch(tmp_path: Path) -> None:
    _, calls = run_script(tmp_path, **starved())
    assert "branch=fix%2Fa%20b" in calls


def test_a_superseded_run_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["annotations"] = {2: [SUPERSEDED, CAPACITY]}
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_cancelled_job_without_the_runner_message_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["annotations"] = {2: [CAPACITY, "The operation was canceled."]}
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_starved_job_next_to_a_superseded_one_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["jobs"] = [job(2, "cancelled"), job(3, "cancelled", "unit (3.14)")]
    fake["annotations"] = {2: [NO_RUNNER], 3: [SUPERSEDED]}
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_starved_job_next_to_a_plainly_cancelled_one_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["jobs"] = [job(2, "cancelled"), job(3, "cancelled", "unit (3.14)")]
    fake["annotations"] = {2: [NO_RUNNER], 3: ["The operation was canceled."]}
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_run_with_a_timed_out_job_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["jobs"] = [job(2, "cancelled"), job(3, "timed_out", "unit (3.14)")]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_run_without_cancelled_jobs_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["jobs"] = [job(1, "success", "lint")]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_the_second_attempt_is_still_rerun(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(run_attempt=2))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"run rerun {RUN_ID} --failed" in calls


def test_a_run_with_a_failed_job_is_left_to_the_author(tmp_path: Path) -> None:
    fake = starved()
    fake["jobs"] = [job(2, "cancelled"), job(3, "failure", "unit (3.14)")]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_pull_request_run_with_a_newer_run_is_not_rerun(tmp_path: Path) -> None:
    fake = starved()
    fake["latest_id"] = RUN_ID + 1
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_main_push_run_is_rerun_even_when_newer_main_runs_exist(tmp_path: Path) -> None:
    fake = starved(event="push", head_branch="main")
    fake["latest_id"] = RUN_ID + 1
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"run rerun {RUN_ID} --failed" in calls


def test_the_third_attempt_is_not_rerun(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(run_attempt=3))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls
    assert "::warning title=러너 미배정 취소::" in result.stdout


def test_the_third_attempt_separates_non_starvation_cancellation_and_failure(tmp_path: Path) -> None:
    fake = starved(run_attempt=3)
    fake["jobs"] = [
        job(1, "cancelled", "macos"),
        job(2, "cancelled", "superseded-job"),
        job(3, "failure", "unit (3.11)"),
    ]
    fake["annotations"] = {
        1: [NO_RUNNER],
        2: ["Canceling since a higher priority waiting request exists"],
    }
    summary = tmp_path / "summary.md"
    result, _ = run_script(tmp_path, summary=summary, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    text = summary.read_text(encoding="utf-8")
    assert "러너 미배정(코드 결함 아님): macos" in text
    assert "기타 취소(새 run 대체·수동 취소 등): superseded-job" in text
    assert "실제 테스트 실패: unit (3.11)" in text
    assert "::warning title=러너 미배정 취소::" not in result.stdout


def test_a_successful_run_is_not_rerun(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(conclusion="success"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_an_unreadable_api_response_fails_without_rerunning(tmp_path: Path) -> None:
    fake = starved()
    write_fake_gh(tmp_path, **fake)  # type: ignore[arg-type]
    (tmp_path / "jobs.json").write_text("not json", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(SCRIPT), str(RUN_ID)],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(tmp_path)},
    )
    assert result.returncode != 0
    assert "run rerun" not in (tmp_path / "calls").read_text(encoding="utf-8")


def test_the_workflow_reacts_to_cancelled_tests_runs_with_write_access_to_actions() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "workflow_run:" in text
    assert "workflows: [tests]" in text
    assert "types: [completed]" in text
    assert "github.event.workflow_run.conclusion == 'cancelled'" in text
    assert "github.event.workflow_run.conclusion == 'failure'" in text
    assert "issues: write" in text
    assert "tools/open_main_failure_issue.sh" in text
    assert "actions: write" in text
    assert "tools/gh_read.sh" in text
    assert "tools/rerun_unassigned.sh ${{ github.event.workflow_run.id }}" in text


def test_a_main_run_that_failed_only_on_the_time_budget_is_rerun(tmp_path: Path) -> None:
    log = pytest_log(
        f"test_a.py::test_x[workflows] - {OVER}",
        f"test_b.py::TestC::test_y - {OVER}",
        summary="2 failed, 12415 passed, 176 skipped",
    )
    result, calls = run_script(tmp_path, **over_budget_run(log))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"run rerun {RUN_ID} --failed" in calls


def test_a_time_budget_failure_next_to_an_assertion_failure_is_not_rerun(tmp_path: Path) -> None:
    log = pytest_log(
        f"test_a.py::test_x - {OVER}",
        "test_b.py::test_y - assert 1 == 2",
        summary="2 failed, 10 passed",
    )
    result, calls = run_script(tmp_path, **over_budget_run(log))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_time_budget_failure_next_to_a_collection_error_is_not_rerun(tmp_path: Path) -> None:
    log = pytest_log(f"test_a.py::test_x - {OVER}", summary="1 failed, 10 passed, 1 error")
    log += f"\n{TS}ERROR tests/unit/test_c.py - ImportError"
    result, calls = run_script(tmp_path, **over_budget_run(log))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_time_budget_failure_on_a_pull_request_is_not_rerun(tmp_path: Path) -> None:
    log = pytest_log(f"test_a.py::test_x - {OVER}", summary="1 failed, 10 passed")
    fake = over_budget_run(log)
    fake["run"] = a_run()
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


def test_a_time_budget_failure_is_not_rerun_past_the_attempt_cap(tmp_path: Path) -> None:
    log = pytest_log(f"test_a.py::test_x - {OVER}", summary="1 failed, 10 passed")
    result, calls = run_script(tmp_path, **over_budget_run(log, run_attempt=3))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls


ASSERTION_LOG = pytest_log("test_b.py::test_y - assert 1 == 2", summary="1 failed, 10 passed")


def test_a_main_run_failing_past_the_attempt_cap_opens_one_issue(tmp_path: Path) -> None:
    log = pytest_log(f"test_a.py::test_x - {OVER}", summary="1 failed, 10 passed")
    result, calls = run_script(tmp_path, **over_budget_run(log, run_attempt=3))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls
    assert calls.count("issue create") == 1
    assert "--label P1" in calls


def test_a_main_run_failing_for_another_reason_opens_an_issue_without_rerun(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **over_budget_run(ASSERTION_LOG))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls
    assert calls.count("issue create") == 1


def test_an_open_issue_with_the_same_cause_blocks_a_new_one(tmp_path: Path) -> None:
    first, calls = run_script(tmp_path, **over_budget_run(ASSERTION_LOG))
    assert first.returncode == 0
    body = calls.split("--body", 1)[1]
    marker = body.split("-->", 1)[0].split("<!--", 1)[1].strip()
    (tmp_path / "calls").unlink()
    fake = over_budget_run(ASSERTION_LOG)
    fake["open_issues"] = [{"number": 7, "body": f"<!-- {marker} -->\nx"}]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue create" not in calls
    assert "#7" in result.stdout


def test_a_different_cause_still_opens_an_issue(tmp_path: Path) -> None:
    fake = over_budget_run(ASSERTION_LOG)
    fake["open_issues"] = [{"number": 7, "body": "<!-- sca-main-failure: 000000000000 -->"}]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("issue create") == 1


def test_a_pull_request_failure_opens_no_issue(tmp_path: Path) -> None:
    fake = over_budget_run(ASSERTION_LOG)
    fake["run"] = a_run()
    fake["jobs"] = [job(2, "failure")]
    result, calls = run_script(tmp_path, **fake)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue create" not in calls


def test_a_main_run_that_only_lost_its_runner_opens_no_issue(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(event="push", head_branch="main", run_attempt=3))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue create" not in calls


ALWAYS = 1000
RUN_URL = f"https://github.com/o/r/actions/runs/{RUN_ID}"
JOBS_PATH = f"actions/runs/{RUN_ID}/jobs"


def failed_main_run(**overrides: object) -> dict[str, object]:
    fake = over_budget_run(ASSERTION_LOG, html_url=RUN_URL, head_sha="abc123")
    fake.update(overrides)
    return fake


@pytest.mark.parametrize("status", ["Not Found (HTTP 404)", "HTTP 502: Bad Gateway"])
@pytest.mark.parametrize("lookup", ["run", "jobs", "annotations"])
def test_a_lookup_that_recovers_still_reruns_once(tmp_path: Path, lookup: str, status: str) -> None:
    result, calls = run_script(tmp_path, **starved(), failures={lookup: 2}, status=status)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("run rerun") == 1
    assert (tmp_path / "sleeps").read_text(encoding="utf-8").split() == ["15", "30"]


@pytest.mark.parametrize("lookup", ["jobs", "logs", "issues"])
def test_a_lookup_that_recovers_opens_the_usual_issue_once(tmp_path: Path, lookup: str) -> None:
    result, calls = run_script(tmp_path, **failed_main_run(), failures={lookup: 2})
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("issue create") == 1
    assert "tests/unit/test_b.py::test_y" in calls


def test_a_failed_lookup_names_its_path_in_the_log(tmp_path: Path) -> None:
    result, _ = run_script(tmp_path, **starved(), failures={"jobs": 1})
    assert JOBS_PATH in result.stderr
    assert "HTTP 404" in result.stderr


def test_an_error_that_is_not_transient_is_not_retried(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(), failures={"jobs": ALWAYS}, status="Forbidden (HTTP 403)")
    assert result.returncode != 0
    assert calls.count(JOBS_PATH) == 1
    assert JOBS_PATH in result.stderr


@pytest.mark.parametrize("attempt", [1, 3])
def test_a_main_failure_whose_jobs_stay_unreadable_opens_an_issue_with_known_facts(
    tmp_path: Path, attempt: int
) -> None:
    fake = failed_main_run()
    fake["run"] = a_run(event="push", head_branch="main", html_url=RUN_URL, head_sha="abc123", run_attempt=attempt)
    result, calls = run_script(tmp_path, **fake, failures={"jobs": ALWAYS})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run rerun" not in calls
    assert calls.count(f"api repos/{{owner}}/{{repo}}/{JOBS_PATH}") == 6
    assert calls.count("issue create") == 1
    body = calls.split("issue create", 1)[1]
    assert RUN_URL in body
    assert "abc123" in body
    assert JOBS_PATH in body
    assert "실패한 잡:" not in body


def test_an_unreadable_main_failure_is_not_opened_twice(tmp_path: Path) -> None:
    _, calls = run_script(tmp_path, **failed_main_run(), failures={"jobs": ALWAYS})
    body = calls.split("--body ", 1)[1]
    (tmp_path / "calls").unlink()
    issues = [{"number": 7, "body": body}]
    result, calls = run_script(tmp_path, **failed_main_run(open_issues=issues), failures={"jobs": ALWAYS})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue create" not in calls
    assert "#7" in result.stdout
    (tmp_path / "calls").unlink()
    _, calls = run_script(tmp_path, **failed_main_run(open_issues=issues), failures={"jobs": 0})
    assert "issue create" not in calls


@pytest.mark.parametrize(("suffix", "created"), [("", 0), ("1", 1)])
def test_an_unreadable_failure_is_matched_to_the_issue_of_the_same_run(
    tmp_path: Path, suffix: str, created: int
) -> None:
    body = f"<!-- sca-main-failure: 000000000000 -->\n- run: {RUN_URL}{suffix}\n"
    fake = failed_main_run(open_issues=[{"number": 7, "body": body}])
    result, calls = run_script(tmp_path, **fake, failures={"jobs": ALWAYS})
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("issue create") == created


@pytest.mark.parametrize(
    "run",
    [a_run(), a_run(event="push", head_branch="main", conclusion="cancelled")],
    ids=["pull_request", "cancelled main"],
)
def test_unreadable_jobs_outside_a_main_failure_write_nothing(tmp_path: Path, run: dict[str, object]) -> None:
    result, calls = run_script(tmp_path, **failed_main_run(run=run), failures={"jobs": ALWAYS})
    assert result.returncode != 0
    assert "run rerun" not in calls
    assert "issue" not in calls


def test_unreadable_annotations_do_not_hide_a_main_failure(tmp_path: Path) -> None:
    fake = failed_main_run()
    fake["run"] = a_run(event="push", head_branch="main", run_attempt=3)
    fake["jobs"] = [job(2, "failure"), job(4, "cancelled", "macos")]
    result, calls = run_script(tmp_path, **fake, failures={"annotations": ALWAYS})
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("issue create") == 1


def test_an_unreadable_run_falls_back_to_the_event_payload(tmp_path: Path) -> None:
    fake = failed_main_run()
    result, calls = run_script(
        tmp_path, **fake, event_payload={"workflow_run": fake["run"]}, failures={"run": ALWAYS, "jobs": ALWAYS}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("issue create") == 1
    assert RUN_URL in calls


def test_the_event_payload_of_another_run_is_not_used(tmp_path: Path) -> None:
    fake = failed_main_run()
    other = {"workflow_run": a_run(id=RUN_ID + 1, event="push", head_branch="main")}
    result, calls = run_script(tmp_path, **fake, event_payload=other, failures={"run": ALWAYS})
    assert result.returncode != 0
    assert "issue create" not in calls


def test_a_failed_rerun_is_not_repeated(tmp_path: Path) -> None:
    result, calls = run_script(tmp_path, **starved(), failures={"rerun": ALWAYS})
    assert result.returncode != 0
    assert calls.count("run rerun") == 1


@pytest.mark.parametrize("jobs_failures", [0, ALWAYS])
def test_a_failed_issue_creation_is_not_repeated(tmp_path: Path, jobs_failures: int) -> None:
    result, calls = run_script(tmp_path, **failed_main_run(), failures={"create": ALWAYS, "jobs": jobs_failures})
    assert result.returncode != 0
    assert calls.count("issue create") == 1
