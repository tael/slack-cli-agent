"""Record in the delegation ledger the ts of a posted message that called another bot in an owner turn.

The reader is DelegationLedger. The format matches the delegation record of the original bot. Nothing is recorded when
the turn is not an owner turn or the recipient is not a bot.
"""

from __future__ import annotations

import json
from pathlib import Path

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.delegation import TTL_SEC, DelegationLedger, DelegationRecorder
from slack_cli_agent.config.profile import Profile

NOW = 1_800_000_000.0
POSTED = ("1700000000.000900", "1700000000.000901")


def recorder(tmp_path: Path, name: str = "examplebot") -> DelegationRecorder:
    return DelegationRecorder(tmp_path / "delegations.json", delegator=name, clock=lambda: NOW)


def rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "delegations.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


class TestRecorder:
    def test_it_writes_one_line_per_ts_in_the_mamechi_form(self, tmp_path: Path) -> None:
        n = recorder(tmp_path).record("C1", "1.0", "1.1", POSTED, "UBOT", scope="일")
        assert n == 2
        got = rows(tmp_path)
        assert [r["message_ts"] for r in got] == list(POSTED)
        assert got[0] == {
            "channel": "C1", "thread_ts": "1.0", "origin_ts": "1.1",
            "message_ts": POSTED[0], "to": "UBOT", "by": "examplebot",
            "scope": "일", "created": NOW, "expires": NOW + TTL_SEC,
        }
        assert TTL_SEC == 1800

    def test_an_expired_line_is_erased_when_writing(self, tmp_path: Path) -> None:
        old = {"message_ts": "0.1", "by": "examplebot", "expires": NOW - 1}
        live = {"message_ts": "0.2", "by": "examplebot", "expires": NOW + 10}
        (tmp_path / "delegations.json").write_text(json.dumps([old, live]), encoding="utf-8")
        recorder(tmp_path).record("C1", "1.0", "1.1", ("2.0",), "UBOT")
        assert [r["message_ts"] for r in rows(tmp_path)] == ["0.2", "2.0"]

    def test_not_written_without_ts_or_recipient(self, tmp_path: Path) -> None:
        assert recorder(tmp_path).record("C1", "1.0", "1.1", (), "UBOT") == 0
        assert recorder(tmp_path).record("C1", "1.0", "1.1", ("2.0",), "") == 0
        assert rows(tmp_path) == []

    def test_scope_is_truncated_to_500_chars(self, tmp_path: Path) -> None:
        recorder(tmp_path).record("C1", "1.0", "1.1", ("2.0",), "UBOT", scope="가" * 900)
        assert len(rows(tmp_path)[0]["scope"]) == 500

    def test_the_ledger_judge_of_a_bot_receiving_fewer_lines_reads_it(self, tmp_path: Path) -> None:
        recorder(tmp_path).record("C1", "1.0", "1.1", ("2.0",), "UGUCHI")
        reader = DelegationLedger(tmp_path / "delegations.json", self_user_id=lambda: "UGUCHI",
                                  own_name="guchi", delegator="examplebot", clock=lambda: NOW + 60)
        assert reader.lookup("C1", "2.0") is not None
        assert reader.lookup("C1", "2.1") is None


class TestPipelineWiring:
    def _run(self, tmp_path: Path, body: str, user: str = "UOWNER", bots: set[str] | None = None):
        rec = recorder(tmp_path)
        pipeline, deps = build_pipeline(
            responses=[ok_response(body=body)],
            asker_is_bot=lambda u: u in (bots if bots is not None else {"UBOT"}),
            delegation_recorder=rec,
            tmp_path=tmp_path,
        )
        deps["publisher"]._message_ts = POSTED
        ctx = make_ctx(user=user)
        pipeline.handle(ctx)
        return ctx, deps

    def test_owner_turn_bot_recipient_post_stays_in_ledger(self, tmp_path: Path) -> None:
        ctx, deps = self._run(tmp_path, "이 건 처리해 주세요.\n[[RECIPIENT:BOT:UBOT]]")
        assert deps["publisher"].posted[0]["text"].startswith("<@UBOT>")
        got = rows(tmp_path)
        assert [r["message_ts"] for r in got] == list(POSTED)
        assert {r["to"] for r in got} == {"UBOT"}
        assert got[0]["channel"] == ctx.channel
        assert got[0]["thread_ts"] == ctx.thread_ts
        assert got[0]["origin_ts"] == ctx.ts
        assert got[0]["scope"].startswith("<@UBOT>")
        recorded = [i for i in deps["audit"].incidents if i["kind"] == "delegation_recorded"]
        assert len(recorded) == 1 and recorded[0]["to"] == "UBOT"

    def test_no_record_when_replying_to_owner(self, tmp_path: Path) -> None:
        self._run(tmp_path, "보고드립니다.\n[[RECIPIENT:OWNER]]")
        assert rows(tmp_path) == []

    def test_not_written_when_owner_answer_body_has_only_bot_mention(self, tmp_path: Path) -> None:
        self._run(tmp_path, "<@UBOT> 에게 물어보겠습니다.\n[[RECIPIENT:OWNER]]")
        assert rows(tmp_path) == []

    def test_does_not_write_bot_marker_that_is_not_a_bot(self, tmp_path: Path) -> None:
        self._run(tmp_path, "부탁합니다.\n[[RECIPIENT:BOT:UHUMAN]]", bots=set())
        assert rows(tmp_path) == []

    def test_non_owner_turn_does_not_write_even_if_answering_bot(self, tmp_path: Path) -> None:
        # A turn called by a bot (including a delegated turn) growing the ledger would chain delegations.
        self._run(tmp_path, "확인했습니다.\n[[RECIPIENT:ASKER]]", user="UBOT")
        assert rows(tmp_path) == []

    def _run_delegated(self, tmp_path: Path, body: str, user: str = "UBOT"):
        from slack_cli_agent.auth.principal import Principal, TrustLevel
        rec = DelegationRecorder(tmp_path / "delegations.json", delegator="guchipachi",
                                 clock=lambda: NOW)
        pipeline, deps = build_pipeline(
            responses=[ok_response(body=body)],
            asker_is_bot=lambda u: u in {"UBOT", "UOTHERBOT"},
            delegation_recorder=rec,
            tmp_path=tmp_path,
        )
        deps["access"].principal_for = lambda channel, u, ts="": Principal(
            user_id=u, channel=channel, trust=TrustLevel.GENERAL,
            is_direct_message=False, is_controller=True, delegated=True,
        )
        deps["publisher"]._message_ts = POSTED
        ctx = make_ctx(user=user)
        pipeline.handle(ctx)
        return ctx, deps

    def test_answer_returned_by_delegated_turn_to_delegator_stays_as_reply(self, tmp_path: Path) -> None:
        # The delegator also sees the original delegation in its own ledger and opens execution permission for only
        # one reply post.
        ctx, _deps = self._run_delegated(tmp_path, "끝냈습니다.\n[[RECIPIENT:ASKER]]")
        got = rows(tmp_path)
        assert [r["message_ts"] for r in got] == list(POSTED)
        assert {r["kind"] for r in got} == {"reply"}
        assert {r["to"] for r in got} == {"UBOT"}
        assert {r["by"] for r in got} == {"guchipachi"}
        assert got[0]["origin_ts"] == ctx.ts

    def test_delegated_turn_handing_to_other_bot_is_not_recorded(self, tmp_path: Path) -> None:
        self._run_delegated(tmp_path, "부탁합니다.\n[[RECIPIENT:BOT:UOTHERBOT]]")
        assert rows(tmp_path) == []

    def test_delegated_turn_answering_owner_is_not_recorded(self, tmp_path: Path) -> None:
        self._run_delegated(tmp_path, "보고드립니다.\n[[RECIPIENT:OWNER]]")
        assert rows(tmp_path) == []

    def test_ledger_write_failure_does_not_turn_answer_into_failure(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        rec = DelegationRecorder(blocker / "delegations.json", delegator="examplebot", clock=lambda: NOW)
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="해 주세요.\n[[RECIPIENT:BOT:UBOT]]")],
            asker_is_bot=lambda u: u == "UBOT",
            delegation_recorder=rec,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx(user="UOWNER"))
        assert outcome.ok is True
        assert len(deps["publisher"].posted) == 1


PROFILE_BASE = {
    "name": "examplebot",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "s"},
    "owner_user_id": "UOWNER",
    "troubleshoot_channel": "C_T",
}


class TestProfile:

    def test_reads_delegation_record_key_as_path(self) -> None:
        p = Profile.from_dict({**PROFILE_BASE, "delegation_record": "~/.examplebot/delegations.json"})
        assert p.delegation_record == Path("~/.examplebot/delegations.json").expanduser()

    def test_no_key_means_not_recorded(self) -> None:
        assert Profile.from_dict(PROFILE_BASE).delegation_record is None


class TestLedgerMode:
    def test_ledger_and_lock_are_owner_only(self, tmp_path: Path) -> None:
        import stat

        path = tmp_path / "delegations.json"
        # A lock file left by the older 0o666 code is tightened on the next write.
        path.with_suffix(".lock").write_text("", encoding="utf-8")
        path.with_suffix(".lock").chmod(0o666)
        DelegationRecorder(path, delegator="examplebot", clock=lambda: NOW).record(
            "C1", "1.0", "1.1", ["2.0"], "UBOT",
        )
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.with_suffix(".lock").stat().st_mode) == 0o600
