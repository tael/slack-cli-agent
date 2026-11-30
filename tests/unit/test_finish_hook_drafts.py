from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard.finish_review import carried_over, draft_key


def test_drafts_round_trip_and_lookup(tmp_path):
    path = finish_hook._drafts_path(tmp_path, "s-1")
    assert finish_hook._read_drafts(path) == ()

    finish_hook._write_drafts(path, (draft_key("원천은 DATAMART.ORDERS 이고\n건수는 12건임"),))

    drafts = finish_hook._read_drafts(path)
    assert carried_over("원천은 DATAMART.ORDERS 이고 건수는 12건임 (x)", drafts)


def test_bad_drafts_file_reads_empty(tmp_path):
    path = finish_hook._drafts_path(tmp_path, "s-2")
    path.write_text("{", encoding="utf-8")

    assert finish_hook._read_drafts(path) == ()


def _run_hook(monkeypatch, tmp_path, action, verdict):
    """finish_hook.main with decide() stubbed to *action* and the corrector to *verdict*."""
    import io
    import json

    from slack_cli_agent.guard import figurative
    from slack_cli_agent.guard.finish_review import StopDecision

    out = tmp_path / "fig.json"
    answer = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
    monkeypatch.setenv(figurative.OUT_ENV, str(out))
    monkeypatch.setenv(figurative.MODE_ENV, "work")
    monkeypatch.setenv("SCA_FINISH_VERIFY", "0")

    class Fake:
        def __call__(self, text, *, work):
            return verdict

    real_start = figurative.Precompute.start
    monkeypatch.setattr(finish_hook.Precompute, "start", classmethod(
        lambda cls, a, env: real_start(a, env, spawn=lambda job: figurative.run_worker(job, corrector=Fake()))))
    monkeypatch.setattr(finish_hook, "decide", lambda *a, **k: StopDecision(action=action))
    payload = {"session_id": "s", "transcript_path": "", "last_assistant_message": answer}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    finish_hook.main(["x"])
    return out


def test_hook_writes_figurative_verdict_when_turn_ends(monkeypatch, tmp_path):
    import json
    out = _run_hook(monkeypatch, tmp_path, "allow", {"changed": False})
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["mode"] == "work" and record["verdict"]["changed"] is False


def test_hook_keeps_blocked_draft_check_for_the_rewrite(monkeypatch, tmp_path):
    out = _run_hook(monkeypatch, tmp_path, "block", {"changed": False})
    assert not out.exists()
    assert list((tmp_path / "fig.json.d").glob("*.json"))


def test_verify_count_moves_only_on_verify_blocks(tmp_path):
    # A gave_up block must not use up the owner turn's verify slot.
    from slack_cli_agent.guard.finish_review import Finding, StopDecision

    gave_up = StopDecision(action="block", findings=(Finding("gave_up", "x", "g"),))
    verify = StopDecision(action="block", findings=(Finding("verify", "x", "g"),))
    released = StopDecision(action="release", findings=(Finding("verify", "x", "g"),))
    path = finish_hook._verify_count_path(tmp_path, "s-3")

    finish_hook._record_verify_block(path, gave_up, 0)
    assert finish_hook._read_count(path) == 0
    finish_hook._record_verify_block(path, released, 0)
    assert finish_hook._read_count(path) == 0
    finish_hook._record_verify_block(path, verify, 0)
    assert finish_hook._read_count(path) == 1
    assert path != finish_hook._count_path(tmp_path, "s-3")


class Test차단판정이름기록:
    """어느 판정이 턴을 되돌렸는지 `finish-hook-blocks.jsonl` 에 남는다.

    audit 에는 건수(`finish_review_blocks`)만 있어서 지연 조사가 대상을 고를 수
    없었다. 줄이 없는 턴은 어떤 판정도 지적하지 않은 턴이고, `names` 가 빈 줄이
    나오면 그것이 결함이다.
    """

    @staticmethod
    def _run(monkeypatch, tmp_path, decision):
        import io
        import json

        monkeypatch.setenv("SCA_FINISH_VERIFY", "0")
        monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(finish_hook, "decide", lambda *a, **k: decision)
        payload = {"session_id": "s-blk", "transcript_path": "", "last_assistant_message": "답"}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        finish_hook.main(["x"])
        path = tmp_path / "finish-hook-blocks.jsonl"
        if not path.exists():
            return []
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_차단한_판정_이름이_남는다(self, monkeypatch, tmp_path) -> None:
        from slack_cli_agent.guard.finish_review import Finding, StopDecision

        rows = self._run(monkeypatch, tmp_path, StopDecision(
            action="block", findings=(Finding("left_pending", "x", "g"), Finding("verify", "y", "g")),
        ))
        assert [r["names"] for r in rows] == [["left_pending", "verify"]]
        assert rows[0]["decision"] == "block"

    def test_되돌리지_못해_내보낸_턴도_남는다(self, monkeypatch, tmp_path) -> None:
        """release 는 지적이 있었는데 예산이 없어 그대로 내보낸 것이라, 기록이
        없으면 그 판정이 무엇을 늦췄는지 영영 안 보인다."""
        from slack_cli_agent.guard.finish_review import Finding, StopDecision

        rows = self._run(monkeypatch, tmp_path, StopDecision(
            action="release", findings=(Finding("gave_up", "x", "g"),)))
        assert [r["names"] for r in rows] == [["gave_up"]]
        assert rows[0]["decision"] == "release"

    def test_지적이_없으면_줄이_안_생긴다(self, monkeypatch, tmp_path) -> None:
        from slack_cli_agent.guard.finish_review import StopDecision

        assert self._run(monkeypatch, tmp_path, StopDecision(action="allow")) == []
