"""Self-modification apply path.

A turn only writes the apply-request marker; the supervisor runs checks, restarts,
rolls back and sends the DM. The summary is carried from the marker's third line, and
the guard env is passed to the turn so it knows the marker path.
"""

from __future__ import annotations

from pathlib import Path

from pipeline_support import swap
from test_supervisor import fake_env

from slack_cli_agent.reliability.restart import ApplyRequest


def test_reads_the_change_summary_from_the_third_line_of_the_marker() -> None:
    request = ApplyRequest.parse("1700000000\nC1:5.0\n답변 형식을 바꿨다\n- a.py 수정\n")
    assert request is not None
    assert request.turn_id == "C1:5.0"
    assert request.note == "답변 형식을 바꿨다\n- a.py 수정"
    assert ApplyRequest.parse(request.render()) == request


def test_does_not_blank_second_line_even_with_summary_only_and_no_turn() -> None:
    text = ApplyRequest(requested_at=1700000000, note="요약").render()
    assert text.splitlines()[1] == "unknown"
    parsed = ApplyRequest.parse(text)
    assert parsed is not None and parsed.turn_id is None and parsed.note == "요약"


def test_a_failed_review_does_not_restart_and_reports_the_failure(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)
    sup = env.supervisor(check=lambda: (False, "FAILED tests/x.py::test_a\n1 failed"))
    assert sup.tick() == "check_failed"
    assert env.kick == []
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1
    assert "점검 실패" in env.dm[0] and "1 failed" in env.dm[0]


def test_an_exception_in_the_review_does_not_restart_and_reports(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)

    def raised() -> tuple[bool, str]:
        raise OSError("pytest 없음")

    assert env.supervisor(check=raised).tick() == "check_failed"
    assert env.kick == []
    assert "점검 실패" in env.dm[0]


def test_passing_the_review_restarts_and_posts_the_change_summary_in_a_dm(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    path = env.marker(age=20)
    stamp = path.stat().st_mtime
    path.write_text(f"{int(stamp)}\nC1:111.2\n답변 형식을 바꿨다\n- a.py 수정\n")
    import os

    os.utime(path, (stamp, stamp))
    calls: list[int] = []

    def pass_through() -> tuple[bool, str]:
        calls.append(1)
        return True, "10 passed"

    assert env.supervisor(check=pass_through).tick() == "restarted"
    assert calls == [1]
    assert "답변 형식을 바꿨다" in env.dm[0] and "- a.py 수정" in env.dm[0]


def test_guard_guidance_has_the_marker_path_and_a_summary_line(monkeypatch) -> None:
    from slack_cli_agent.guard.pretool import restart_guard

    monkeypatch.setenv("RESTART_GUARD_MARKER", "/x/apply-request")
    hint = restart_guard._marker_hint()
    assert "/x/apply-request" in hint and "변경 요약" in hint


def test_claude_turn_environment_passes_guard_marker_path() -> None:
    from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

    env = ClaudeEnvironmentPolicy("test").build({
        "PATH": "/bin",
        "RESTART_GUARD_MARKER": "/s/apply-request",
        "RESTART_GUARD_LABELS": "local.t.worker,local.t.ingress",
    })
    assert env["RESTART_GUARD_MARKER"] == "/s/apply-request"
    assert env["RESTART_GUARD_LABELS"] == "local.t.worker,local.t.ingress"


def test_pipeline_carries_marker_path_on_turn(tmp_path: Path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
    env = app.restart_guard_env()
    request, _running = app._profile.paths.apply_requests
    assert env["RESTART_GUARD_MARKER"] == str(request)
    assert app._profile.launch_label in env["RESTART_GUARD_LABELS"]


def test_pipeline_merges_guard_environment_into_engine_environment(tmp_path: Path) -> None:
    from pipeline_builders import build_pipeline, make_ctx, ok_response

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    swap(pipeline, restart_env={"RESTART_GUARD_MARKER": "/s/apply-request"})
    pipeline.handle(make_ctx(channel="C1", user="UOWNER"))
    env = deps["runner"].calls[0].engine_env
    assert env["RESTART_GUARD_MARKER"] == "/s/apply-request"
    assert env["TURN_ID"].startswith("C1:")


def test_marker_path_is_not_carried_in_non_owner_turn(tmp_path: Path) -> None:
    # Knowing the marker path would let a non-owner turn request a restart. Self-apply is a path open only to owner
    # turns.
    from pipeline_builders import build_pipeline, make_ctx, ok_response

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    swap(pipeline, restart_env={
        "RESTART_GUARD_MARKER": "/s/apply-request",
        "RESTART_GUARD_LABELS": "local.t",
        "RESTART_GUARD_SERVICES": "local.t.worker,local.t.ingress",
    })
    pipeline.handle(make_ctx(channel="C1", user="U1"))
    env = deps["runner"].calls[0].engine_env
    assert "RESTART_GUARD_MARKER" not in env
    assert "RESTART_GUARD_LABELS" not in env
    assert "RESTART_GUARD_SERVICES" not in env
    assert env["TURN_ID"].startswith("C1:")


def test_delegated_turn_gets_service_lists_but_not_marker_or_owner_turn() -> None:
    from pipeline_builders import make_ctx

    from slack_cli_agent.auth.principal import Principal, TrustLevel
    from slack_cli_agent.core.pipeline_env import EngineEnv

    env_builder = object.__new__(EngineEnv)
    env_builder._restart_env = {
        "RESTART_GUARD_MARKER": "/s/apply-request",
        "RESTART_GUARD_LABELS": "local.t",
        "RESTART_GUARD_SERVICES": "local.t.worker,local.t.ingress",
    }

    principal = Principal(
        user_id="UBOT",
        channel="C1",
        trust=TrustLevel.GENERAL,
        is_direct_message=False,
        is_controller=True,
        delegated=True,
    )
    out = env_builder._owner_restart_env(make_ctx(channel="C1", user="UBOT"), principal)
    assert out == {
        "RESTART_GUARD_LABELS": "local.t",
        "RESTART_GUARD_SERVICES": "local.t.worker,local.t.ingress",
    }
    assert "RESTART_GUARD_MARKER" not in out
    assert "SCA_OWNER_TURN" not in out


def test_the_check_command_splits_pass_by_exit_code_and_returns_output() -> None:
    import sys

    from slack_cli_agent.supervise_cli import _run_check

    ok, out = _run_check([sys.executable, "-c", "print('1 failed'); raise SystemExit(1)"])
    assert ok is False and "1 failed" in out
    assert _run_check([sys.executable, "-c", "pass"])[0] is True
    ok, out = _run_check(["/없는/명령"])
    assert ok is False and "실행 실패" in out


def test_supervise_passes_check_command_to_the_supervisor(tmp_path: Path) -> None:
    import argparse
    import io
    import json

    from slack_cli_agent.cli import SlackCliAgent
    from slack_cli_agent.supervise_cli import SuperviseCommand

    (tmp_path / "t.json").write_text(json.dumps({
        "name": "t", "state_dir": str(tmp_path / "s"), "owner_user_id": "U1",
        "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
    }), encoding="utf-8")
    seen: list[object] = []

    class fake_supervisor:
        def tick(self) -> None:
            return None

    def factory(profile: object, args: argparse.Namespace) -> fake_supervisor:
        seen.append(args.check_command)
        return fake_supervisor()

    SlackCliAgent([SuperviseCommand(supervisor_factory=factory)]).run([
        "supervise", "--profile", "t", "--profile-dir", str(tmp_path), "--once",
        "--check-command", "python -m pytest -q tests",
    ], io.StringIO())
    assert seen == ["python -m pytest -q tests"]


def test_owner_turn_carries_self_resolve_rule() -> None:
    from slack_cli_agent.prompt.sections import OWNER_SELF_RESOLVE

    assert "터미널 명령" in OWNER_SELF_RESOLVE
    assert "승인을 묻지 않고" in OWNER_SELF_RESOLVE
    assert "브랜치 푸시, PR, rebase 머지는 실행 범위" in OWNER_SELF_RESOLVE
    assert "머지가 배포" in OWNER_SELF_RESOLVE
    assert "main 직접 푸시" in OWNER_SELF_RESOLVE
    assert "git push와 원격 반영" not in OWNER_SELF_RESOLVE
    assert "삭제, 원격 반영" not in OWNER_SELF_RESOLVE


def test_bundled_role_notes_follow_the_pr_merge_deploy_policy() -> None:
    """The old "git push and remote apply" line read as pushing main directly."""
    from importlib import resources

    prompts = resources.files("slack_cli_agent.assets") / "prompts"
    for name in ("owner_note.md", "operator_note.md", "operator_full_note.md"):
        text = (prompts / name).read_text(encoding="utf-8")
        assert "git push와 원격 반영" not in text, name
        assert "main" in text and "직접 푸시" in text, name
        assert "PR" in text, name


def test_owner_turn_marker_equals_turn_id_on_owner_turn_only(tmp_path: Path) -> None:
    from pipeline_builders import build_pipeline, make_ctx, ok_response

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    pipeline.handle(make_ctx(channel="C1", user="UOWNER"))
    owner_env = deps["runner"].calls[0].engine_env
    assert owner_env["SCA_OWNER_TURN"] == owner_env["TURN_ID"]

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    pipeline.handle(make_ctx(channel="C1", user="U1"))
    assert "SCA_OWNER_TURN" not in deps["runner"].calls[0].engine_env
