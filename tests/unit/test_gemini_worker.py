from __future__ import annotations

import argparse
import importlib.util
import io
import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config import default_agents as da
from slack_cli_agent.config import gemini_worker
from slack_cli_agent.engine import agy_run
from slack_cli_agent.guard.pretool.worker_wait_cap import WORKER_WAIT_SEC
from slack_cli_agent.routing import workflow_router
from slack_cli_agent.routing.workflow_router import GEMINI_WORKER, ROUTER_VERSION, gemini_shadow

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "src" / "slack_cli_agent" / "assets" / "engine" / "hooks" / "langfuse_hook.py.asset"


class TestClassifyFailure:
    @pytest.mark.parametrize(
        ("stderr", "reason"),
        [
            ("HTTP 429 Too Many Requests", agy_run.RATE_LIMIT),
            ("rate limit hit", agy_run.RATE_LIMIT),
            ("RESOURCE_EXHAUSTED", agy_run.RATE_LIMIT),
            ("Quota exceeded for model", agy_run.QUOTA),
            ("429 quota reached", agy_run.QUOTA),
            ("some other error", None),
            ("", None),
        ],
    )
    def test_stderr_maps_to_reason(self, stderr: str, reason: str | None) -> None:
        assert agy_run.classify_failure(stderr) == reason

    def test_timeout_wins(self) -> None:
        assert agy_run.classify_failure("429", timed_out=True) == agy_run.TIMEOUT

    def test_marker_line(self) -> None:
        assert agy_run.fallback_marker("quota") == "GEMINI_FALLBACK reason=quota"


class TestCapOutput:
    def test_short_text_is_unchanged(self) -> None:
        assert agy_run.cap_output("abc", 3) == "abc"

    def test_long_text_is_cut_with_a_mark(self) -> None:
        out = agy_run.cap_output("a" * 10, 4)
        assert out.startswith("aaaa\n") and agy_run.TRUNCATION_MARK in out and "a" * 5 not in out


class TestExtractAnswer:
    def test_last_result_event_response(self) -> None:
        lines = [{"event": "step_update"}, {"event": "result", "result": {"response": " 답 "}}]
        assert agy_run.extract_answer("\n".join(json.dumps(x) for x in lines)) == "답"

    def test_falls_back_to_raw_text(self) -> None:
        assert agy_run.extract_answer("plain\n") == "plain"


class _Done:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class TestRun:
    def _run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, behavior: Any, **env: str,
    ) -> tuple[int, str, dict[str, Any]]:
        seen: dict[str, Any] = {}

        def fake(cmd: list[str], **kwargs: Any) -> Any:
            seen.update(cmd=cmd, **kwargs)
            if isinstance(behavior, BaseException):
                raise behavior
            return behavior

        monkeypatch.setattr("slack_cli_agent.engine.agy_run.subprocess.run", fake)
        out = io.StringIO()
        code = agy_run.run("질문", {agy_run.STATE_DIR_ENV: str(tmp_path), **env}, out)
        return code, out.getvalue(), seen

    def test_success_prints_answer_and_uses_default_timeout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        stdout = json.dumps({"event": "result", "result": {"response": "요약"}})
        code, out, seen = self._run(monkeypatch, tmp_path, _Done(stdout))
        assert (code, out.strip()) == (0, "요약")
        assert seen["timeout"] == agy_run.DEFAULT_TIMEOUT_SEC and seen["cmd"][0] == gemini_worker.AGY_BINARY

    def test_timeout_env_and_output_cap(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        code, out, seen = self._run(
            monkeypatch, tmp_path, _Done("x" * 50),
            **{agy_run.TIMEOUT_ENV: "30", agy_run.MAX_CHARS_ENV: "10"},
        )
        assert code == 0 and seen["timeout"] == 30 and agy_run.TRUNCATION_MARK in out

    def test_timeout_gives_marker_exit_code_and_a_record(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        code, out, _ = self._run(monkeypatch, tmp_path, agy_run.TimeoutExpired("agy", 1))
        assert code == agy_run.FALLBACK_EXIT and out.strip() == "GEMINI_FALLBACK reason=timeout"
        row = json.loads((tmp_path / agy_run.FALLBACK_LOG).read_text(encoding="utf-8").splitlines()[0])
        assert row["kind"] == "gemini_fallback" and row["reason"] == "timeout"

    def test_brief_run_ends_with_its_own_marker_before_a_worker_is_cut(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: dict[str, Any] = {}

        def fake(cmd: list[str], **kwargs: Any) -> Any:
            seen.update(cmd=cmd, **kwargs)
            raise agy_run.TimeoutExpired("agy", 1)

        monkeypatch.setattr("slack_cli_agent.engine.agy_run.subprocess.run", fake)
        monkeypatch.setenv(agy_run.TIMEOUT_ENV, "300")
        monkeypatch.delenv(agy_run.STATE_DIR_ENV, raising=False)
        parser = argparse.ArgumentParser()
        command = agy_run.AgyRunCommand()
        command.add_arguments(parser)
        out = io.StringIO()
        code = command.execute(parser.parse_args(["--brief", "질문"]), out)
        assert code == agy_run.FALLBACK_EXIT and "GEMINI_FALLBACK reason=timeout" in out.getvalue()
        assert seen["timeout"] + 15 <= WORKER_WAIT_SEC
        assert seen["cmd"][seen["cmd"].index("--effort") + 1] == "low"
        assert seen["cmd"][-1].startswith("질문")

    def test_rate_limit_is_not_retried(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls: list[int] = []
        done = _Done("", "429 Too Many Requests", 1)

        def fake(cmd: list[str], **kwargs: Any) -> Any:
            calls.append(1)
            return done

        monkeypatch.setattr("slack_cli_agent.engine.agy_run.subprocess.run", fake)
        out = io.StringIO()
        assert agy_run.run("q", {}, out) == agy_run.FALLBACK_EXIT
        assert calls == [1] and "reason=rate_limit" in out.getvalue()

    def test_other_failure_has_no_marker(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        code, out, _ = self._run(monkeypatch, tmp_path, _Done("", "boom", 2))
        assert code == agy_run.FAILURE_EXIT and "GEMINI_FALLBACK" not in out
        assert not (tmp_path / agy_run.FALLBACK_LOG).exists()

    def test_missing_binary(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        code, out, _ = self._run(monkeypatch, tmp_path, FileNotFoundError("agy"))
        assert code == agy_run.FAILURE_EXIT and "GEMINI_FALLBACK" not in out

    def test_bad_env_values_use_defaults(self) -> None:
        assert agy_run._positive({agy_run.TIMEOUT_ENV: "abc"}, agy_run.TIMEOUT_ENV, 7) == 7
        assert agy_run._positive({agy_run.TIMEOUT_ENV: "-1"}, agy_run.TIMEOUT_ENV, 7) == 7


class TestRouteShadow:
    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("이 영상 요약해줘 https://www.youtube.com/watch?v=abc", "youtube"),
            ("https://youtu.be/abc 정리해 줘", "youtube"),
            ("유튜브 영상 요약 부탁", "youtube"),
            ("RAG 학습 노트 초안 써줘", "note"),
            ("벡터 DB 비교 리서치해 줘", "research"),
            ("전기차 시장 넓게 조사", "research"),
        ],
    )
    def test_hit(self, text: str, kind: str) -> None:
        assert gemini_shadow(text) == kind
        decision = workflow_router.route(text)
        assert decision.shadow_workflow == GEMINI_WORKER and decision.shadow_kind == kind

    @pytest.mark.parametrize("text", ["안녕", "서울 날씨 알려줘", "이 함수 왜 느려?", ""])
    def test_miss(self, text: str) -> None:
        assert gemini_shadow(text) == ""
        assert workflow_router.route(text).shadow_workflow == ""

    @pytest.mark.parametrize(
        "text",
        ["내 메일 요약해줘", "캘린더 일정 조사해 줘", "내 이력서 리서치", "소송 자료 요약", "옵시디언 노트 초안 써줘"],
    )
    def test_personal_material_is_excluded(self, text: str) -> None:
        assert gemini_shadow(text) == ""

    def test_workflow_id_is_never_changed(self) -> None:
        text = "유튜브 영상 요약해줘"
        assert workflow_router.route(text).workflow_id == workflow_router.DEFAULT_WORKFLOW
        assert workflow_router.route("날씨 리서치해 줘").workflow_id == workflow_router.WEB_LOOKUP

    def test_version_is_bumped(self) -> None:
        assert ROUTER_VERSION == "rule-v6"


class TestRegistrationAndFlag:
    def test_flag_default_off(self) -> None:
        assert gemini_worker.enabled({}) is False
        assert gemini_worker.enabled({gemini_worker.ENABLED_ENV: "0"}) is False
        assert gemini_worker.enabled({gemini_worker.ENABLED_ENV: "1"}) is True

    def test_flag_off_leaves_default_agents_without_gemini(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(gemini_worker.ENABLED_ENV, raising=False)
        assert "gemini" not in da.default_agents()

    def test_flag_on_registers_gemini_with_bash_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(gemini_worker.ENABLED_ENV, "1")
        agent = da.default_agents()["gemini"]
        assert agent.tools == ("Bash",) and agent.description

class TestInstructionFile:
    def test_file_states_scope_ban_and_fallback(self) -> None:
        text = (REPO / "src/slack_cli_agent/assets/agents/gemini.md").read_text(encoding="utf-8")
        assert text.startswith("너는 Gemini 위임 작업자 gemini 다")
        for needle in ("agy-run", "개인 자료", "볼트 쓰기", "봇 설정", "GEMINI_FALLBACK reason=", "lookup"):
            assert needle in text

    def test_description_and_tools_come_from_the_table(self) -> None:
        model, tools, description = da._TABLE["gemini"]
        assert tools == ("Bash",) and model == "sonnet" and "Gemini" in description

    def test_profile_symlink_matches_asset(self) -> None:
        link = REPO / "profiles/agents/gemini.md"
        assert link.resolve() == (REPO / "src/slack_cli_agent/assets/agents/gemini.md").resolve()


class TestHookTags:
    def _hook(self) -> Any:
        spec = importlib.util.spec_from_loader("lf_hook_probe", loader=None)
        assert spec
        source = HOOK.read_text(encoding="utf-8")
        start = source.index("def _short(")
        end = source.index("def collect_ack_sidecar")
        start2 = source.index("def collect_gemini_shadow")
        end2 = source.index("def read_prompt_manifest")
        namespace: dict[str, Any] = {"os": __import__("os")}
        exec("from typing import Any, Dict, List, Tuple\n" + source[start:end] + source[start2:end2], namespace)
        return namespace["collect_gemini_shadow"]

    def test_tags_and_metadata_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        collect = self._hook()
        monkeypatch.setenv("SCA_GEMINI_SHADOW", "hit")
        monkeypatch.setenv("SCA_WORK_KIND", "youtube")
        assert collect() == (["gemini_shadow:hit", "work:youtube"], {"gemini_shadow": "hit", "work_kind": "youtube"})

    def test_absent_env_adds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        collect = self._hook()
        monkeypatch.delenv("SCA_GEMINI_SHADOW", raising=False)
        assert collect() == ([], {})

    def test_pipeline_env_helper(self) -> None:
        from slack_cli_agent.core.pipeline_env import _gemini_shadow_env

        assert _gemini_shadow_env("유튜브 영상 요약해줘") == {"SCA_GEMINI_SHADOW": "hit", "SCA_WORK_KIND": "youtube"}
        assert _gemini_shadow_env("안녕") == {"SCA_GEMINI_SHADOW": "miss", "SCA_WORK_KIND": "other"}


class TestRunRecords:
    def test_success_is_recorded_with_turn_id(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        stdout = json.dumps({"event": "result", "result": {"response": "요약"}})
        monkeypatch.setattr(
            "slack_cli_agent.engine.agy_run.subprocess.run", lambda *a, **k: _Done(stdout),
        )
        code = agy_run.run("질문", {agy_run.STATE_DIR_ENV: str(tmp_path), "TURN_ID": "C1:1.2"}, io.StringIO())
        row = json.loads((tmp_path / agy_run.FALLBACK_LOG).read_text(encoding="utf-8").splitlines()[0])
        assert code == 0 and row["kind"] == "gemini_ok" and row["turn_id"] == "C1:1.2"

    def test_fallback_row_carries_turn_id(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(
            "slack_cli_agent.engine.agy_run.subprocess.run", lambda *a, **k: _Done("", "429 Too Many Requests", 1),
        )
        agy_run.run("질문", {agy_run.STATE_DIR_ENV: str(tmp_path), "TURN_ID": "C1:1.2"}, io.StringIO())
        row = json.loads((tmp_path / agy_run.FALLBACK_LOG).read_text(encoding="utf-8").splitlines()[0])
        assert row["kind"] == "gemini_fallback" and row["turn_id"] == "C1:1.2"

    def test_failure_is_not_recorded_as_ok(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr("slack_cli_agent.engine.agy_run.subprocess.run", lambda *a, **k: _Done("", "boom", 2))
        agy_run.run("질문", {agy_run.STATE_DIR_ENV: str(tmp_path)}, io.StringIO())
        assert not (tmp_path / agy_run.FALLBACK_LOG).exists()


def _load_tool() -> Any:
    spec = importlib.util.spec_from_file_location("gemini_hit_rate", REPO / "tools" / "gemini_hit_rate.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _request(n: int, shadow: bool) -> dict[str, Any]:
    workflow = GEMINI_WORKER if shadow else ""
    return {"kind": "request", "channel": "C1", "message_ts": f"{n}.0", "route_shadow_workflow": workflow}


class TestHitRateTool:
    def test_shadow_name_matches_router(self) -> None:
        assert _load_tool().SHADOW_WORKFLOW == GEMINI_WORKER

    def test_counts_served_and_fallback_by_turn_id(self) -> None:
        tool = _load_tool()
        audit = [_request(i, True) for i in range(4)] + [_request(9, False)]
        runs = [
            {"kind": "gemini_ok", "turn_id": "C1:0.0"},
            {"kind": "gemini_ok", "turn_id": "C1:1.0"},
            {"kind": "gemini_fallback", "turn_id": "C1:2.0"},
            {"kind": "gemini_ok", "turn_id": "C1:9.0"},
        ]
        result = tool.compute(audit, runs)
        assert (result["shadow_turns"], result["served_turns"], result["fallback_turns"]) == (4, 2, 1)
        assert result["served_rate"] == 0.5 and result["fallback_rate"] == pytest.approx(1 / 3)

    def test_threshold_passes_and_fails_on_a_simulated_run(self) -> None:
        tool = _load_tool()
        audit = [_request(i, True) for i in range(20)]
        good = [{"kind": "gemini_ok", "turn_id": f"C1:{i}.0"} for i in range(18)]
        good += [{"kind": "gemini_fallback", "turn_id": f"C1:{i}.0"} for i in (18, 19)]
        assert tool.passes(tool.compute(audit, good))
        bad = [{"kind": "gemini_ok", "turn_id": f"C1:{i}.0"} for i in range(10)]
        bad += [{"kind": "gemini_fallback", "turn_id": f"C1:{i}.0"} for i in range(10, 20)]
        assert not tool.passes(tool.compute(audit, bad))
        assert not tool.passes(tool.compute(audit[:5], good[:5]))

    def test_main_check_exit_code(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        tool = _load_tool()
        (tmp_path / "audit.jsonl").write_text(
            "\n".join(json.dumps(_request(i, True)) for i in range(20)) + "\nnot json\n", encoding="utf-8",
        )
        (tmp_path / "gemini_fallback.jsonl").write_text(
            "\n".join(json.dumps({"kind": "gemini_ok", "turn_id": f"C1:{i}.0"}) for i in range(20)) + "\n",
            encoding="utf-8",
        )
        assert tool.main([str(tmp_path), "--check"]) == 0
        assert json.loads(capsys.readouterr().out)["served_rate"] == 1.0
        (tmp_path / "gemini_fallback.jsonl").unlink()
        assert tool.main([str(tmp_path), "--check"]) == 1


DELEGABLE = [
    "https://youtu.be/abc 정리해 줘", "이 영상 요약해줘 https://www.youtube.com/watch?v=abc", "유튜브 영상 요약 부탁",
    "RAG 학습 노트 초안 써줘", "트랜스포머 노트 초안 작성", "벡터 DB 비교 리서치해 줘", "전기차 시장 넓게 조사",
    "경쟁사 자료 조사 부탁", "LLM 평가 방법 조사해줘", "쿠버네티스 공부 노트 초안 써줘",
]
PERSONAL = [
    "내 메일 요약해줘", "캘린더 일정 조사해 줘", "내 이력서 리서치", "소송 자료 요약", "옵시디언 노트 초안 써줘",
    "볼트에 있는 유튜브 요약 정리해줘", "private 저장소 리서치해줘",
]


class TestActivationCorpus:
    def test_recall_and_no_personal_leak(self) -> None:
        hits = sum(1 for text in DELEGABLE if gemini_shadow(text))
        assert hits / len(DELEGABLE) >= 0.8
        assert [text for text in PERSONAL if gemini_shadow(text)] == []
