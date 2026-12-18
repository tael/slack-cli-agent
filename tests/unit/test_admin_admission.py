"""Both entry points share one admin-command decision; catchup-recovered commands bypassed it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_admin import make_profile

from slack_cli_agent.admin.admission import AdminAdmission
from slack_cli_agent.admin.command import AdminContext, AdminResult
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.storage.admin_claims import AdminClaims, ClaimState


class stub_router:
    def __init__(self, result: AdminResult | None) -> None:
        self._result = result
        self.body: list[str] = []

    def matches(self, text: str) -> bool:
        return self._result is not None

    def dispatch(self, text: str, ctx: AdminContext) -> AdminResult | None:
        self.body.append(text)
        return self._result


def request(text: str = "!ping") -> RequestContext:
    return RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.0", text=text)


def admin_context(tmp_path: Path):
    profile = make_profile(tmp_path)
    channels = ChannelRegistry(Path("/nonexistent.json"))

    def build(ctx: RequestContext) -> AdminContext:
        return AdminContext(
            principal=Principal(
                user_id=ctx.user, channel=ctx.channel, trust=TrustLevel.OWNER,
                is_direct_message=ctx.is_direct_message,
            ),
            channel=ctx.channel, thread_ts=ctx.thread_ts,
            channels=channels, profile=profile, text=ctx.text,
        )

    return build


def judge(
    tmp_path: Path, result: AdminResult | None, sending: list[Any] | None = None
) -> AdminAdmission:
    sending = sending if sending is not None else []
    return AdminAdmission(
        router=stub_router(result),
        context_builder=admin_context(tmp_path),
        reply=lambda channel, thread_ts, message: sending.append((channel, thread_ts, message)),
    )


class TestCommandEndsOnTheSpot:
    def test_if_it_is_a_command_it_returns_true(self, tmp_path: Path) -> None:
        assert judge(tmp_path, AdminResult(message="pong")).handled(request()) is True

    def test_if_it_is_a_command_it_sends_the_answer(self, tmp_path: Path) -> None:
        sending: list[Any] = []
        judge(tmp_path, AdminResult(message="pong"), sending).handled(request())
        assert sending == [("C1", "1.0", "pong")]

    def test_if_it_is_not_a_command_it_returns_false(self, tmp_path: Path) -> None:
        assert judge(tmp_path, None).handled(request("오늘 날씨")) is False

    def test_if_it_is_not_a_command_nothing_is_sent(self, tmp_path: Path) -> None:
        sending: list[Any] = []
        judge(tmp_path, None, sending).handled(request("오늘 날씨"))
        assert sending == []

    def test_command_with_insufficient_permission_also_ends_on_the_spot(self, tmp_path: Path) -> None:
        """Falling through to the model would run an unauthorized command as a model request."""
        verdict = judge(tmp_path, AdminResult(message="권한 없음", applied=False))
        assert verdict.handled(request()) is True

    def test_command_that_changed_nothing_also_ends_on_the_spot(self, tmp_path: Path) -> None:
        """AdminResult.applied means config changed, not that the request finished."""
        verdict = judge(tmp_path, AdminResult(message="목록에 없습니다", applied=False))
        assert verdict.handled(request()) is True

    def test_response_is_sent_even_if_nothing_changed(self, tmp_path: Path) -> None:
        sending: list[Any] = []
        judge(
            tmp_path, AdminResult(message="목록에 없습니다", applied=False), sending
        ).handled(request())
        assert sending == [("C1", "1.0", "목록에 없습니다")]

    def test_command_handling_survives_even_if_the_response_cannot_be_sent(self, tmp_path: Path) -> None:
        """If a publish failure fell through to the model, the same command would run twice."""
        def raised(channel: str, thread_ts: str, message: str) -> None:
            raise RuntimeError("슬랙 오류")

        verdict = AdminAdmission(
            router=stub_router(AdminResult(message="pong")),
            context_builder=admin_context(tmp_path),
            reply=raised,
        )
        assert verdict.handled(request()) is True


class TestTwoEntrancesUseSameVerdict:
    """Wiring must inject the same class on both sides, or they diverge again."""

    def test_intake_judges_with_this_class(self) -> None:
        import inspect

        from slack_cli_agent.core import ingress

        body = inspect.getsource(ingress.IngressService)
        assert "AdminAdmission" in body or "self._admin.handled" in body

    def test_worker_also_accepts_this_class(self) -> None:
        import inspect

        from slack_cli_agent.core.worker import Worker

        assert "admin" in inspect.signature(Worker.__init__).parameters

    def test_assembly_plugs_the_same_judge_into_both_sides(self) -> None:
        import inspect

        from slack_cli_agent.core.application import Application
        from slack_cli_agent.core.wiring.ingress import IngressWiring

        body = inspect.getsource(Application) + inspect.getsource(IngressWiring)
        assert body.count("_admin_admission()") >= 2

    def test_assembly_plugs_in_the_marker_applier(self) -> None:
        """A missing injection means no marker, so catchup re-runs the command."""
        import inspect

        from slack_cli_agent.core.wiring.ingress import IngressWiring

        body = inspect.getsource(IngressWiring.admin_admission)
        assert "markers=app.reactions()" in body


class TestCompletionMarkerAttachedWhenCommandHandled:
    """Without the marker, catchup sees the message as unprocessed and picks it up again."""

    def _marker(self, tmp_path: Path, result: AdminResult | None) -> list[Any]:
        from slack_cli_agent.slack.reactions import ReactionMarker

        stamped: list[Any] = []

        class stub_client:
            def reactions_add(self, channel: str, timestamp: str, name: str) -> None:
                stamped.append(("add", channel, timestamp, name))

            def reactions_remove(self, channel: str, timestamp: str, name: str) -> None:
                stamped.append(("remove", channel, timestamp, name))

        verdict = AdminAdmission(
            router=stub_router(result),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            markers=ReactionMarker(stub_client()),
        )
        verdict.handled(request())
        return stamped

    def test_if_it_is_a_command_it_attaches_the_done_marker(self, tmp_path: Path) -> None:
        assert ("add", "C1", "1.1", "white_check_mark") in self._marker(
            tmp_path, AdminResult(message="pong")
        )

    def test_if_it_is_not_a_command_it_attaches_no_marker(self, tmp_path: Path) -> None:
        assert self._marker(tmp_path, None) == []

    def test_verdict_runs_even_without_a_marker(self, tmp_path: Path) -> None:
        """Even if wiring omits the injection, commands must not leak to the model."""
        verdict = AdminAdmission(
            router=stub_router(AdminResult(message="pong")),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
        )
        assert verdict.handled(request()) is True


class TestClaimsOnlyForCommands:
    """Claiming is a DB write; doing it per request would block the socket handler on DB locks."""

    def _verdict(self, tmp_path, claims, result=..., router=None):
        if result is ...:
            result = AdminResult(message="pong")
        return AdminAdmission(
            router=router or stub_router(result),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            claims=claims,
            owner="ingress",
        )

    def test_if_it_is_not_a_command_it_takes_no_occupancy(self, tmp_path: Path, database) -> None:
        claims = AdminClaims(database)
        self._verdict(tmp_path, claims, result=None).handled(request("오늘 날씨"))
        assert claims.state("C1", "1.1") is None

    def test_if_it_is_a_command_it_takes_occupancy_and_closes_as_done(self, tmp_path: Path, database) -> None:
        claims = AdminClaims(database)
        self._verdict(tmp_path, claims).handled(request())
        assert claims.state("C1", "1.1") is ClaimState.DONE

    def test_does_not_rerun_already_picked_command(self, tmp_path: Path, database) -> None:
        """Another process already ran it; some commands give a different result when run twice."""
        claims = AdminClaims(database)
        claims.claim("C1", "1.1", owner="worker")
        router = stub_router(AdminResult(message="pong"))
        verdict = self._verdict(tmp_path, claims, router=router)
        assert verdict.handled(request()) is True
        assert router.body == []

    def test_closes_as_failure_and_returns_true_when_execution_blows_up(self, tmp_path: Path, database) -> None:
        """Falling through to the model would repeat side effects that already happened."""
        claims = AdminClaims(database)

        class raising_router:
            def matches(self, text: str) -> bool:
                return True

            def dispatch(self, text, ctx):
                raise RuntimeError("터짐")

        verdict = self._verdict(tmp_path, claims, router=raising_router())
        assert verdict.handled(request()) is True
        assert claims.state("C1", "1.1") is ClaimState.FAILED

    def test_verdict_runs_even_without_ledger(self, tmp_path: Path) -> None:
        """Even if wiring omits the injection, commands must not leak to the model."""
        verdict = AdminAdmission(
            router=stub_router(AdminResult(message="pong")),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
        )
        assert verdict.handled(request()) is True


class TestNoExecutionIfLedgerUnavailable:
    """Without a usable claim another process could run the same command; raise so the caller decides."""

    def _verdict(self, tmp_path, claims, markers=None, router=None):
        return AdminAdmission(
            router=router or stub_router(AdminResult(message="pong")),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            markers=markers,
            claims=claims,
            owner="ingress",
        )

    class _raising_ledger:
        def claim(self, channel, ts, *, owner):
            raise RuntimeError("DB 오류")

        def finish(self, channel, ts, *, owner, ok, failure=""):
            raise RuntimeError("DB 오류")

    def test_without_occupancy_the_command_is_not_run(self, tmp_path: Path) -> None:
        from slack_cli_agent.admin.admission import ClaimUnavailable

        router = stub_router(AdminResult(message="pong"))
        verdict = self._verdict(tmp_path, self._raising_ledger(), router=router)
        with pytest.raises(ClaimUnavailable):
            verdict.handled(request())
        assert router.body == []

    def test_without_occupancy_the_marker_is_not_attached_either(self, tmp_path: Path) -> None:
        """A marker would make catchup treat it as processed and stop looking for it."""
        from slack_cli_agent.slack.reactions import ReactionMarker

        stamped: list[Any] = []

        class stub_client:
            def reactions_add(self, channel: str, timestamp: str, name: str) -> None:
                stamped.append(name)

            def reactions_remove(self, channel: str, timestamp: str, name: str) -> None:
                pass

        from slack_cli_agent.admin.admission import ClaimUnavailable

        verdict = self._verdict(tmp_path, self._raising_ledger(), markers=ReactionMarker(stub_client()))
        with pytest.raises(ClaimUnavailable):
            verdict.handled(request())
        assert stamped == []


class TestNoCompletionMarkerAfterReclaim:
    """A late completion marker over the reclaimer's failure mark would undo the reclaim."""

    def test_failing_to_terminate_does_not_attach_the_marker(self, tmp_path: Path, database) -> None:
        from slack_cli_agent.slack.reactions import ReactionMarker

        stamped: list[Any] = []

        class stub_client:
            def reactions_add(self, channel: str, timestamp: str, name: str) -> None:
                stamped.append(name)

            def reactions_remove(self, channel: str, timestamp: str, name: str) -> None:
                pass

        claims = AdminClaims(database)

        class slow_router:
            def matches(self, text: str) -> bool:
                return True

            def dispatch(self, text, ctx):
                claims.reclaim_stale(claims._now() + 1)
                return AdminResult(message="pong")

        verdict = AdminAdmission(
            router=slow_router(),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            markers=ReactionMarker(stub_client()),
            claims=claims,
            owner="ingress",
        )
        verdict.handled(request())
        assert "white_check_mark" not in stamped


class TestWhenMatchedButNoResult:
    def test_closes_ledger_and_hands_over_to_model(self, tmp_path: Path, database) -> None:
        """Leaving it RUNNING makes the reclaim sweep mistake it for a dead process."""
        claims = AdminClaims(database)

        class empty_result_router:
            def matches(self, text: str) -> bool:
                return True

            def dispatch(self, text, ctx):
                return None

        verdict = AdminAdmission(
            router=empty_result_router(),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            claims=claims,
            owner="ingress",
        )
        assert verdict.handled(request()) is False
        assert claims.state("C1", "1.1") is ClaimState.DONE


def test_thread_reply_command_answers_through_thread_reply(tmp_path: Path) -> None:
    flat: list[Any] = []
    threaded: list[Any] = []
    admission = AdminAdmission(
        router=stub_router(AdminResult(message="완료")),
        context_builder=admin_context(tmp_path),
        reply=lambda channel, thread_ts, message: flat.append(message),
        thread_reply=lambda channel, thread_ts, message: threaded.append((thread_ts, message)),
    )
    admission.handled(request())
    assert threaded == [("1.0", "완료")] and flat == []


def test_top_level_command_answers_through_reply(tmp_path: Path) -> None:
    flat: list[Any] = []
    threaded: list[Any] = []
    admission = AdminAdmission(
        router=stub_router(AdminResult(message="완료")),
        context_builder=admin_context(tmp_path),
        reply=lambda channel, thread_ts, message: flat.append(message),
        thread_reply=lambda channel, thread_ts, message: threaded.append(message),
    )
    admission.handled(RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="!ping"))
    assert flat == ["완료"] and threaded == []
