from __future__ import annotations

import json
import subprocess
from typing import Any

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.guard.base import GuardContext
from slack_cli_agent.guard.figurative import (
    FIGURATIVE_CHECK_SYSTEM,
    FIGURATIVE_CHECK_SYSTEM_WORK,
    MODE_ENV,
    OUT_ENV,
    FigurativeGuard,
    ModelFigurativeCorrector,
    Precompute,
    apply_fixes,
    body_key,
    figurative_accept,
    fix_ok,
    is_chat_channel,
    read_precomputed,
)

ON = RuntimeSettings().override({"figurative_check": True})
WORK_BODY = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3


class FakeCorrector:
    def __init__(self, verdict: dict[str, Any] | None) -> None:
        self.verdict = verdict
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, text: str, *, work: bool) -> dict[str, Any] | None:
        self.calls.append((text, work))
        return self.verdict


def _guard(corrector: FakeCorrector, *, chat: bool = False, settings: RuntimeSettings = ON) -> FigurativeGuard:
    return FigurativeGuard(settings, is_chat=lambda _c: chat, corrector=corrector)


class TestChitchatChannelVerdict:
    def test_chat_active_is_chatter(self) -> None:
        assert is_chat_channel(ChannelConfig(channel_id="C1", chat="active"))

    def test_mode_chat_is_small_talk(self) -> None:
        assert is_chat_channel(ChannelConfig(channel_id="C1", mode="chat"))

    def test_default_channel_and_unregistered_are_business(self) -> None:
        assert not is_chat_channel(ChannelConfig(channel_id="C1"))
        assert not is_chat_channel(None)


class TestAcceptanceCheck:
    def test_a_vanished_mention_is_rejected(self) -> None:
        assert not figurative_accept("<@U1> 안녕하세요 반갑습니다", "안녕하세요 반갑습니다 여러분")

    def test_a_changed_link_is_rejected(self) -> None:
        assert not figurative_accept("자료 https://a.example/x 참고", "자료 https://a.example/y 참고")

    def test_rejects_if_length_is_under_half(self) -> None:
        assert not figurative_accept("가" * 100, "가" * 40)

    def test_the_mention_link_is_kept_and_a_similar_length_is_accepted(self) -> None:
        assert figurative_accept("<@U1> 이 코드는 시한폭탄이다 https://a.b",
                                 "<@U1> 이 코드는 장애 위험이 크다 https://a.b")


class TestGuard:
    def test_when_off_it_does_not_call_correction(self) -> None:
        corrector = FakeCorrector({"changed": True, "text": "x"})
        result = _guard(corrector, settings=RuntimeSettings()).apply(WORK_BODY, GuardContext(channel="C1"))
        assert not result.changed and corrector.calls == []

    def test_work_channel_metaphor_becomes_standard_word(self) -> None:
        fixed = WORK_BODY.replace("맞닿은", "연결된")
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        result = _guard(corrector).apply(WORK_BODY, GuardContext(channel="C1"))
        assert result.changed and result.body == fixed
        assert corrector.calls[0][1] is True
        assert result.detail["mode"] == "work"
        assert result.detail["fixes"] == [{"before": "맞닿은", "after": "연결된"}]

    def test_work_channel_short_answer_is_skipped(self) -> None:
        corrector = FakeCorrector({"changed": True, "text": "x"})
        result = _guard(corrector).apply("네 확인했습니다", GuardContext(channel="C1"))
        assert not result.changed and corrector.calls == []

    def test_chat_channel_fixes_short_answer_into_chat_mode_too(self) -> None:
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "출근하네요", "after": "오네요"}]})
        result = _guard(corrector, chat=True).apply("졸음이 출근하네요", GuardContext(channel="C1"))
        assert result.body == "졸음이 오네요"
        assert corrector.calls[0][1] is False
        assert result.detail["mode"] == "chat"

    def test_when_mention_preservation_fails_the_original_text_is_kept(self) -> None:
        body = "<@U1> " + WORK_BODY
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "<@U1> 이번", "after": "이번"}]})
        result = _guard(corrector).apply(body, GuardContext(channel="C1"))
        assert not result.changed and result.body == body
        assert result.detail == {"rejected": True}

    def test_correction_failure_keeps_original_text(self) -> None:
        result = _guard(FakeCorrector(None)).apply(WORK_BODY, GuardContext(channel="C1"))
        assert not result.changed and result.body == WORK_BODY

    def test_trailing_double_bracket_marker_is_stripped_before_handing_off_and_reattached_after(self) -> None:
        body = WORK_BODY + "\n[[WATCH: 배치 완료]]"
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        result = _guard(corrector).apply(body, GuardContext(channel="C1"))
        assert "[[WATCH" not in corrector.calls[0][0]
        assert result.body.endswith("[[WATCH: 배치 완료]]")
        assert "연결된" in result.body

    def test_silent_answer_is_skipped(self) -> None:
        corrector = FakeCorrector({"changed": True, "text": "x"})
        result = _guard(corrector, chat=True).apply("[[침묵]]", GuardContext(channel="C1"))
        assert not result.changed and corrector.calls == []


class TestModelCorrector:
    def _runner(self, stdout: str, seen: list[Any]):
        def run(cmd, **kwargs):
            seen.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        return run

    def test_work_mode_runs_without_work_guideline_and_tools(self) -> None:
        seen: list[Any] = []
        out = json.dumps({"changed": True, "text": "고친 답"}, ensure_ascii=False)
        corrector = ModelFigurativeCorrector(
            runner=self._runner(out, seen), executable="claude",
            env={"ANTHROPIC_API_KEY": "k", "PATH": "/bin"})
        assert corrector("원문", work=True) == {"changed": True, "text": "고친 답"}
        cmd, kwargs = seen[0]
        assert cmd[cmd.index("--system-prompt") + 1] == FIGURATIVE_CHECK_SYSTEM_WORK
        assert cmd[cmd.index("--tools") + 1] == ""
        assert kwargs["input"] == "<reply>\n원문\n</reply>"
        assert "ANTHROPIC_API_KEY" not in kwargs["env"]

    def test_chat_mode_uses_forced_wit_item(self) -> None:
        seen: list[Any] = []
        ModelFigurativeCorrector(runner=self._runner("{}", seen), executable="claude")("x", work=False)
        assert seen[0][0][seen[0][0].index("--system-prompt") + 1] == FIGURATIVE_CHECK_SYSTEM
        assert "억지 위트" in FIGURATIVE_CHECK_SYSTEM
        assert "억지 위트" not in FIGURATIVE_CHECK_SYSTEM_WORK

    def test_none_when_json_missing_or_exception(self) -> None:
        assert ModelFigurativeCorrector(runner=self._runner("설명뿐", []), executable="c")("x", work=True) is None

        def boom(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 1)
        assert ModelFigurativeCorrector(runner=boom, executable="c")("x", work=True) is None


class TestReviewSupplement:
    def test_body_over_upper_bound_skips_correction_so_tail_is_not_lost(self, caplog) -> None:
        body = WORK_BODY * 120
        assert len(body) > 6000
        corrector = FakeCorrector({"changed": True, "text": body[:6000].replace("맞닿은", "연결된")})
        with caplog.at_level("INFO", logger="slack_cli_agent.guard.figurative"):
            result = _guard(corrector).apply(body, GuardContext(channel="C1"))
        assert not result.changed and result.body == body
        assert corrector.calls == []
        assert "too long" in caplog.text

    def test_the_model_corrector_does_not_truncate_the_input(self) -> None:
        seen: list[Any] = []

        def run(cmd, **kwargs):
            seen.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        ModelFigurativeCorrector(runner=run, executable="c")("가" * 7000, work=True)
        assert seen[0]["input"] == "<reply>\n" + "가" * 7000 + "\n</reply>"

    def test_leaves_warning_when_rejected(self, caplog) -> None:
        body = "<@U1> " + WORK_BODY
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "<@U1> 이번", "after": "이번"}]})
        with caplog.at_level("WARNING", logger="slack_cli_agent.guard.figurative"):
            _guard(corrector).apply(body, GuardContext(channel="C1"))
        assert "rejected" in caplog.text

    def test_corrector_failure_leaves_warning(self, caplog) -> None:
        with caplog.at_level("WARNING", logger="slack_cli_agent.guard.figurative"):
            result = _guard(FakeCorrector(None)).apply(WORK_BODY, GuardContext(channel="C1"))
        assert result.body == WORK_BODY
        assert "could not run" in caplog.text

    def test_rejects_when_number_changes(self) -> None:
        assert not figurative_accept("실패 1,234건이 맞닿은 지점에서 났다", "실패 1,243건이 연결된 지점에서 났다")

    def test_change_inside_code_block_is_rejected(self) -> None:
        original = "쿼리가 맞닿은 부분\n```sql\nSELECT a FROM t\n```\n입니다"
        revised = "쿼리가 연결된 부분\n```sql\nSELECT b FROM t\n```\n입니다"
        assert not figurative_accept(original, revised)

    def test_rejected_if_double_bracket_marker_vanishes_mid_body(self) -> None:
        original = "확인 부탁드립니다\n[[ASK]]\n이 결과가 맞닿은 지점입니다"
        revised = "확인 부탁드립니다\n이 결과가 연결된 지점입니다 여기"
        assert not figurative_accept(original, revised)

    def test_accepts_when_numeric_code_marker_is_unchanged(self) -> None:
        original = "1,234건이 맞닿은 부분\n```\nSELECT 1\n```\n[[ASK]]\n끝"
        revised = "1,234건이 연결된 부분\n```\nSELECT 1\n```\n[[ASK]]\n끝"
        assert figurative_accept(original, revised)


class TestPhraseCorrection:
    def test_changes_only_phrase_and_leaves_the_rest(self) -> None:
        text, applied, dropped = apply_fixes("A 맞닿은 B. C 맞닿은 D.", [{"before": "맞닿은", "after": "연결된"}],
                                             work=True)
        assert text == "A 연결된 B. C 연결된 D." and dropped == 0 and len(applied) == 1

    def test_drops_phrase_not_in_body(self) -> None:
        text, applied, dropped = apply_fixes("원문", [{"before": "없는 말", "after": "다른 말"}], work=True)
        assert text == "원문" and applied == [] and dropped == 1

    def test_a_correction_that_appends_content_is_discarded(self) -> None:
        assert not fix_ok("젤리빈 몸", "길쭉하고 둥근 타원형 몸", work=True)
        assert fix_ok("붙어 있음", "연결되어 있음", work=True)

    def test_work_channel_does_not_accept_deletion(self) -> None:
        assert not fix_ok("농담입니다", "", work=True)
        assert fix_ok("농담입니다", "", work=False)

    def test_discards_one_character_phrases_and_number_changes(self) -> None:
        assert not fix_ok("칸", "열", work=True)
        assert not fix_ok("3건이 붙음", "4건이 연결됨", work=True)

    def test_reflects_remainder_even_if_discarding_only_some(self) -> None:
        body = "배치는 정산 파이프라인과 맞닿은 지점에서 실패했고 졸음이 출근했습니다. " * 3
        corrector = FakeCorrector({"changed": True, "fixes": [
            {"before": "맞닿은", "after": "연결된"},
            {"before": "졸음이", "after": "아주 길게 덧붙인 전혀 다른 설명이"},
        ]})
        result = _guard(corrector).apply(body, GuardContext(channel="C1"))
        assert "연결된" in result.body and "졸음이" in result.body
        assert result.detail["dropped"] == 1


class TestCodeTerms:
    def test_it_substitutes_without_a_model(self) -> None:
        corrector = FakeCorrector({"changed": False})
        result = _guard(corrector).apply("탈출구 1 : 형제 호출이 있으면 통과함", GuardContext(channel="C1"))
        assert result.body == "예외 1 : 같은 응답의 다른 호출이 있으면 통과함"
        assert corrector.calls == []
        assert result.detail["source"] == "code_terms"

    def test_passes_substituted_body_to_corrector(self) -> None:
        corrector = FakeCorrector({"changed": False})
        _guard(corrector).apply(WORK_BODY + " 탈출구", GuardContext(channel="C1"))
        assert "예외" in corrector.calls[0][0] and "탈출구" not in corrector.calls[0][0]


class TestPrecalculation:
    def _pre(self, body: str, verdict: dict[str, Any], mode: str = "work") -> dict[str, Any]:
        return {"key": body_key(body), "mode": mode, "verdict": verdict}

    def test_same_body_uses_stop_hook_verdict_and_does_not_call_the_corrector(self) -> None:
        corrector = FakeCorrector({"changed": False})
        pre = self._pre(WORK_BODY, {"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        result = _guard(corrector).apply(WORK_BODY, GuardContext(channel="C1", figurative_precomputed=pre))
        assert corrector.calls == [] and "연결된" in result.body
        assert result.detail["source"] == "stop_hook"

    def test_nothing_to_fix_verdict_is_used_as_is(self) -> None:
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        pre = self._pre(WORK_BODY, {"changed": False})
        result = _guard(corrector).apply(WORK_BODY, GuardContext(channel="C1", figurative_precomputed=pre))
        assert corrector.calls == [] and not result.changed

    def test_corrects_directly_if_body_differs(self) -> None:
        corrector = FakeCorrector({"changed": False})
        pre = self._pre("전혀 다른 초안 " * 20, {"changed": False})
        _guard(corrector).apply(WORK_BODY, GuardContext(channel="C1", figurative_precomputed=pre))
        assert len(corrector.calls) == 1

    def test_when_the_mode_differs_it_corrects_directly(self) -> None:
        corrector = FakeCorrector({"changed": False})
        pre = self._pre(WORK_BODY, {"changed": False}, mode="chat")
        _guard(corrector).apply(WORK_BODY, GuardContext(channel="C1", figurative_precomputed=pre))
        assert len(corrector.calls) == 1

    def test_a_body_where_only_the_mention_changed_counts_as_the_same_body(self) -> None:
        corrector = FakeCorrector({"changed": False})
        long_body = WORK_BODY * 4
        pre = self._pre(long_body + " 오너", {"changed": False})
        _guard(corrector).apply(long_body + " <@U1>", GuardContext(channel="C1", figurative_precomputed=pre))
        assert corrector.calls == []


class TestStopHookCalculation:
    """Each Stop checks only the lines no earlier draft had checked."""

    def _env(self, tmp_path) -> dict[str, str]:
        return {OUT_ENV: str(tmp_path / "f.json"), MODE_ENV: "work"}

    def _inline(self, corrector):
        from slack_cli_agent.guard.figurative import run_worker
        seen: list[str] = []

        def spawn(job):
            seen.append(json.loads(job.read_text(encoding="utf-8"))["text"])
            run_worker(job, corrector=corrector)
        return spawn, seen

    def test_saving_a_verdict_to_a_file_and_reading_it_back_removes_the_folder_too(self, tmp_path) -> None:
        spawn, _ = self._inline(FakeCorrector({"changed": False}))
        job = Precompute.start(WORK_BODY + "\n[[WATCH: x]]", self._env(tmp_path), spawn=spawn)
        assert job is not None
        record = job.finish(5)
        assert record is not None and record["key"] == body_key(WORK_BODY)
        precomputed = read_precomputed(str(tmp_path / "f.json"))
        assert precomputed is not None and precomputed["verdict"]["changed"] is False
        assert not (tmp_path / "f.json").exists() and not (tmp_path / "f.json.d").exists()

    def test_rewrite_passes_only_new_lines_to_corrector_and_reuses_earlier_draft_corrections(self, tmp_path) -> None:
        first = "첫 줄은 정산 파이프라인과 맞닿은 지점입니다 " * 2 + "\n둘째 줄은 그대로 둡니다 아주 길게 씁니다 " * 2
        corrector = FakeCorrector({"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        spawn, _seen = self._inline(corrector)
        Precompute.start(first, self._env(tmp_path), spawn=spawn)
        final = first + "\n셋째 줄은 재작성에서 새로 생긴 문장입니다"
        spawn2, seen2 = self._inline(FakeCorrector({"changed": False}))
        job = Precompute.start(final, self._env(tmp_path), spawn=spawn2)
        assert job is not None
        record = job.finish(5)
        assert seen2 == ["셋째 줄은 재작성에서 새로 생긴 문장입니다"]
        assert record is not None and record["verdict"]["fixes"] == [{"before": "맞닿은", "after": "연결된"}]

    def test_does_not_call_model_if_no_new_lines(self, tmp_path) -> None:
        spawn, _ = self._inline(FakeCorrector({"changed": False}))
        Precompute.start(WORK_BODY, self._env(tmp_path), spawn=spawn)
        spawn2, seen2 = self._inline(FakeCorrector({"changed": False}))
        job = Precompute.start(WORK_BODY + " ", self._env(tmp_path), spawn=spawn2)
        assert job is not None
        assert seen2 == [] and not job.started
        record = job.finish(5)
        assert record is not None and record["verdict"] == {"changed": False, "fixes": []}

    def test_drops_correction_of_vanished_phrase(self, tmp_path) -> None:
        spawn, _ = self._inline(FakeCorrector({"changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]}))
        Precompute.start(WORK_BODY, self._env(tmp_path), spawn=spawn)
        spawn2, _ = self._inline(FakeCorrector({"changed": False}))
        job = Precompute.start(WORK_BODY.replace("맞닿은", "이어진"), self._env(tmp_path), spawn=spawn2)
        assert job is not None
        record = job.finish(5)
        assert record is not None and record["verdict"]["fixes"] == []

    def test_a_short_work_answer_and_missing_config_do_not_start(self, tmp_path) -> None:
        spawn, _ = self._inline(FakeCorrector({}))
        assert Precompute.start("네", self._env(tmp_path), spawn=spawn) is None
        assert Precompute.start(WORK_BODY, {}, spawn=spawn) is None

    def test_corrector_failure_leaves_no_file(self, tmp_path) -> None:
        spawn, _ = self._inline(FakeCorrector(None))
        job = Precompute.start(WORK_BODY, self._env(tmp_path), spawn=spawn)
        assert job is not None and job.finish(5) is None and not (tmp_path / "f.json").exists()

    def test_missing_file_is_none(self, tmp_path) -> None:
        assert read_precomputed(str(tmp_path / "none.json")) is None
        assert read_precomputed(None) is None
