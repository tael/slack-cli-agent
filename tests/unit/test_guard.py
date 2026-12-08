"""OutputGuard pipeline tests."""

from __future__ import annotations

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard, RerunRequest
from slack_cli_agent.guard.mentions import AddresseeGuard, PlainMentionGuard
from slack_cli_agent.guard.pipeline import GuardPipeline, PipelineResult
from slack_cli_agent.guard.rewrite import RewriteLossGuard
from slack_cli_agent.guard.watch import (
    PROMISE_WITHOUT_WATCH_RE,
    WATCH_RE,
    WATCH_SUPERSEDED_TAG,
    WatchPromiseGuard,
    same_watch_target,
    watch_due_at,
)


class _AlwaysChanges(OutputGuard):
    name = "always_changes"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(body=body + "!", changed=True, detail={"added": "!"})


class _NeverChanges(OutputGuard):
    name = "never_changes"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(body=body, changed=False)


class _RequestsRerun(OutputGuard):
    name = "requests_rerun"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(
            body=body,
            changed=False,
            rerun=RerunRequest(reason="test", rewrite_prompt="다시 써라", guard_name=self.name),
        )


class TestGuardContext:
    def test_defaults_are_empty(self) -> None:
        ctx = GuardContext()
        assert ctx.mention_names == {}
        assert ctx.previous_body is None
        assert ctx.is_rewrite_retry is False




class TestPlainMentionGuard:
    @pytest.fixture
    def names(self) -> dict[str, str]:
        return {"홍길동": "U0EXAMPLE01", "홍길동 개발팀": "U0EXAMPLE02"}

    def test_replaces_longest_name_first(self, names: dict[str, str]) -> None:
        """Replace longer names first; replacing a short name first leaves the tail."""
        guard = PlainMentionGuard()
        ctx = GuardContext(mention_names=names)
        result = guard.apply("@홍길동 개발팀 님 확인 부탁드립니다", ctx)
        assert result.changed is True
        assert result.body == "<@U0EXAMPLE02> 확인 부탁드립니다"
        assert result.detail["names"] == ["홍길동 개발팀"]

    def test_code_span_is_untouched(self, names: dict[str, str]) -> None:
        guard = PlainMentionGuard()
        ctx = GuardContext(mention_names=names)
        body = "코드에 `@홍길동` 있음"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_fenced_code_block_is_untouched(self, names: dict[str, str]) -> None:
        guard = PlainMentionGuard()
        ctx = GuardContext(mention_names=names)
        body = "```\n@홍길동 예시\n```"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_unknown_name_is_untouched(self, names: dict[str, str]) -> None:
        guard = PlainMentionGuard()
        ctx = GuardContext(mention_names=names)
        body = "@모름 님"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_empty_table_is_untouched(self) -> None:
        guard = PlainMentionGuard()
        ctx = GuardContext()
        body = "@홍길동 님"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body




class TestAddresseeGuard:
    def test_addressing_the_asker_is_untouched(self) -> None:
        guard = AddresseeGuard()
        ctx = GuardContext(asker_id="U123", is_owner=False, owner_user_id="UOWNER")
        body = "<@U123> 님 확인했습니다"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_wrong_target_is_stripped_without_notice(self) -> None:
        guard = AddresseeGuard()
        ctx = GuardContext(asker_id="U123", is_owner=False, owner_user_id="UOWNER")
        result = guard.apply("<@U999> 님 확인했습니다", ctx)
        assert result.changed is True
        assert result.detail["wrong_target"] == "U999"
        assert result.body == "확인했습니다"
        assert "첫머리를 지웠습니다" not in result.body

    def test_owner_calling_owner_id_is_untouched(self) -> None:
        guard = AddresseeGuard()
        ctx = GuardContext(asker_id="U123", is_owner=True, owner_user_id="UOWNER")
        body = "<@UOWNER> 님 확인했습니다"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_peer_bot_at_head_is_kept(self) -> None:
        """Peer bots count as bots even when lookup fails; Application._is_bot_or_peer decides that and is passed in."""
        guard = AddresseeGuard(is_bot=lambda uid: uid == "UPEER")
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER")
        body = "<@UPEER> 이 건 같이 봐 주세요"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_any_bot_account_at_head_is_kept(self) -> None:
        guard = AddresseeGuard(is_bot=lambda uid: uid == "UBOT")
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER")
        body = "<@UBOT> 안부 전합니다"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body

    def test_bot_lookup_error_is_treated_as_person(self) -> None:
        def broken(_uid: str) -> bool:
            raise RuntimeError("users_info 실패")

        guard = AddresseeGuard(is_bot=broken)
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER")
        result = guard.apply("<@U999> 확인했습니다", ctx)
        assert result.changed is True
        assert result.body == "확인했습니다"

    def test_person_mentioned_in_request_is_kept(self) -> None:
        guard = AddresseeGuard(is_bot=lambda _uid: False)
        ctx = GuardContext(
            asker_id="U123", owner_user_id="UOWNER",
            request_text="새로 오신 <@UA> 님 <@UB|비> 님이랑 인사해",
        )
        for target in ("UA", "UB"):
            body = f"<@{target}> 님 반갑습니다"
            result = guard.apply(body, ctx)
            assert result.changed is False, target
            assert result.body == body

    def test_mention_inside_request_code_span_does_not_count(self) -> None:
        guard = AddresseeGuard(is_bot=lambda _uid: False)
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER", request_text="이 형식 `<@UA>` 맞아?")
        result = guard.apply("<@UA> 님 맞습니다", ctx)
        assert result.changed is True
        assert result.body == "맞습니다"

    def test_unrelated_person_is_still_stripped_with_request_mentions(self) -> None:
        guard = AddresseeGuard(is_bot=lambda uid: uid == "UPEER")
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER", request_text="<@UA> 한테 전해줘")
        result = guard.apply("<@UZ> 님 확인했습니다", ctx)
        assert result.changed is True
        assert result.detail["wrong_target"] == "UZ"
        assert result.body == "확인했습니다"

    def test_no_leading_mention_is_untouched(self) -> None:
        guard = AddresseeGuard()
        ctx = GuardContext(asker_id="U123", owner_user_id="UOWNER")
        body = "그냥 본문"
        result = guard.apply(body, ctx)
        assert result.changed is False
        assert result.body == body




class TestRewriteLossGuard:
    def _settings(self) -> RuntimeSettings:
        return RuntimeSettings()

    def test_no_previous_body_means_no_judgement(self) -> None:
        guard = RewriteLossGuard(self._settings())
        result = guard.apply("아무 답", GuardContext())
        assert result.changed is False

    def test_short_before_is_not_judged_by_ratio(self) -> None:
        guard = RewriteLossGuard(self._settings())
        ctx = GuardContext(previous_body="짧다")
        result = guard.apply("더 짧", ctx)
        assert result.changed is False

    def test_shrunk_past_ratio_keeps_both(self) -> None:
        guard = RewriteLossGuard(self._settings())
        before = "가" * 250
        after = "가" * 100
        ctx = GuardContext(previous_body=before)
        result = guard.apply(after, ctx)
        assert result.changed is True
        assert result.detail["lost"] is True
        assert result.body == f"{before}\n\n{after}"

    def test_within_ratio_is_untouched(self) -> None:
        guard = RewriteLossGuard(self._settings())
        before = "가" * 250
        after = "가" * 200
        ctx = GuardContext(previous_body=before)
        result = guard.apply(after, ctx)
        assert result.changed is False
        assert result.body == after




class TestWatchPromiseGuard:
    def test_watch_tag_is_extracted_and_stripped(self) -> None:
        guard = WatchPromiseGuard()
        body = "확인했습니다.\n\n[[WATCH: dag_id=foo run_id=bar]]"
        result = guard.apply(body, GuardContext())
        assert result.changed is True
        assert result.body == "확인했습니다."
        assert result.detail["watch_desc"] == "dag_id=foo run_id=bar"
        assert result.rerun is None

    def test_watch_needing_action_requests_rerun(self) -> None:
        guard = WatchPromiseGuard()
        body = (
            "재기동 예약했습니다.\n\n[[WATCH: 재기동 뒤 ps 로 worker PID 교체를 확인하고 "
            "실제 요청을 보내 상태줄이 뜨는지 확인]]"
        )
        result = guard.apply(body, GuardContext())
        assert result.rerun is not None
        assert result.rerun.reason == "watch_needs_action"
        assert "watch_desc" not in result.detail

    def test_watch_needing_action_registers_after_retry(self) -> None:
        guard = WatchPromiseGuard()
        body = "답.\n\n[[WATCH: [테스트] 요청으로 상태줄 확인]]"
        result = guard.apply(body, GuardContext(is_rewrite_retry=True))
        assert result.rerun is None
        assert result.detail["watch_desc"] == "[테스트] 요청으로 상태줄 확인"

    def test_readable_evidence_watch_is_registered(self) -> None:
        guard = WatchPromiseGuard()
        body = (
            "답.\n\n[[WATCH: worker.pid 가 17:23 이후 값인지와 worker.err.log 에 "
            "'에이전트 상태 설정 : status=processing' 이 찍혔는지 확인]]"
        )
        result = guard.apply(body, GuardContext())
        assert result.rerun is None
        assert result.detail["watch_desc"].startswith("worker.pid")

    def test_plain_answer_is_untouched(self) -> None:
        guard = WatchPromiseGuard()
        body = "그냥 답변입니다"
        result = guard.apply(body, GuardContext())
        assert result.changed is False
        assert result.rerun is None

    def test_promise_without_tag_requests_rerun_without_calling_engine(self) -> None:
        guard = WatchPromiseGuard()
        body = "지켜보다가 끝나면 보고하겠습니다."
        result = guard.apply(body, GuardContext())
        assert result.changed is False
        assert result.body == body
        assert result.detail["promise_without_watch"] is True
        assert result.rerun is not None
        assert result.rerun.guard_name == "watch_promise"
        assert "[[WATCH:" in result.rerun.rewrite_prompt

    def test_retry_still_failing_cuts_sentence_and_appends_fallback(self) -> None:
        guard = WatchPromiseGuard()
        body = "지켜보다가 끝나면 보고하겠습니다."
        ctx = GuardContext(is_rewrite_retry=True)
        result = guard.apply(body, ctx)
        assert result.changed is True
        assert result.rerun is None
        assert result.body == "추가 확인은 재요청 필요."
        assert result.detail["promise_without_watch_retry_failed"] is True

    def test_regexes_match_original(self) -> None:
        assert WATCH_RE.search("그냥 답변입니다") is None
        assert PROMISE_WITHOUT_WATCH_RE.search("확인했습니다. 추가 조치는 없습니다.") is None
        assert PROMISE_WITHOUT_WATCH_RE.search("배포 후 반영되면 말씀드릴게요.") is not None

    def test_기한_태그가_있으면_due와_desc를_함께_뽑는다(self) -> None:
        guard = WatchPromiseGuard()
        body = "확인했습니다.\n\n[[WATCH@2026-09-26: 배포 파이프라인 완료 여부]]"
        result = guard.apply(body, GuardContext())
        assert result.changed is True
        assert result.body == "확인했습니다."
        assert result.detail["watch_desc"] == "배포 파이프라인 완료 여부"
        assert result.detail["watch_due"] == "2026-09-26"

    def test_기한_없는_태그는_watch_due가_빈값이다(self) -> None:
        guard = WatchPromiseGuard()
        result = guard.apply("[[WATCH: 작업 상태]]", GuardContext())
        assert result.detail["watch_due"] == ""


class TestWatchRE기한그룹:
    def test_기한_있는_태그가_그룹으로_잡힌다(self) -> None:
        m = WATCH_RE.search("[[WATCH@2026-09-26: 대상]]")
        assert m is not None
        assert m.group("due") == "2026-09-26"
        assert m.group("desc") == "대상"

    def test_기한_없는_태그는_due가_None이다(self) -> None:
        m = WATCH_RE.search("[[WATCH: 대상]]")
        assert m is not None
        assert m.group("due") is None
        assert m.group("desc") == "대상"

    def test_자릿수가_다른_날짜는_기한으로_안_잡는다(self) -> None:
        """The whole tag fails to match; if the date slot is not filled after @ it does not fall back to plain WATCH
        either (same strictness as the original).
        """
        assert WATCH_RE.search("[[WATCH@내일: 대상]]") is None


class TestWatchDueAt:
    def test_날짜를_그날_9시_KST로_바꾼다(self) -> None:
        from datetime import datetime

        from slack_cli_agent.core.timezones import KST

        assert watch_due_at("2026-09-26") == datetime(2026, 9, 26, 9, 0, tzinfo=KST).timestamp()

    def test_빈값은_None이다(self) -> None:
        assert watch_due_at("") is None
        assert watch_due_at(None) is None

    def test_형식이_맞아도_달력에_없는_날짜는_None이다(self) -> None:
        assert watch_due_at("2026-13-40") is None


class TestSameWatchTarget:
    def test_긴_식별자가_겹치면_같은_대상이다(self) -> None:
        assert same_watch_target(
            "airflow dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
            "airflow dag_id=ingest_orders_daily run_id=scheduled__2026-09-26 재확인",
        ) is True

    def test_식별자가_겹치지_않으면_다른_대상이다(self) -> None:
        assert same_watch_target(
            "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
            "dag_id=billing_export_weekly run_id=scheduled__2026-10-01",
        ) is False

    def test_짧은_일반_낱말만_있으면_비교_대상이_없다(self) -> None:
        assert same_watch_target("배포 확인", "배포 확인") is False
        assert same_watch_target("", "") is False


class TestWatchSupersededTag:
    def test_표식_문자열이_같다(self) -> None:
        assert WATCH_SUPERSEDED_TAG == "[[WATCH_SUPERSEDED]]"




class TestGuardPipeline:
    def test_applies_guards_in_order_and_records_details(self) -> None:
        pipeline = GuardPipeline([_NeverChanges(), _AlwaysChanges()])
        result = pipeline.run("본문", GuardContext())
        assert isinstance(result, PipelineResult)
        assert result.body == "본문!"
        assert result.changed is True
        assert result.applied == ("always_changes",)
        assert result.details == {"always_changes": {"added": "!"}}
        assert result.rerun is None

    def test_no_guard_changes_anything(self) -> None:
        pipeline = GuardPipeline([_NeverChanges()])
        result = pipeline.run("본문", GuardContext())
        assert result.body == "본문"
        assert result.changed is False
        assert result.applied == ()

    def test_rerun_stops_pipeline_without_calling_engine(self) -> None:
        """Only checks that the rerun request reaches the caller; re-invoking the engine is not the pipeline's job."""
        after_rerun = _AlwaysChanges()
        pipeline = GuardPipeline([_RequestsRerun(), after_rerun])
        result = pipeline.run("본문", GuardContext())
        assert result.rerun is not None
        assert result.rerun.reason == "test"
        assert result.rerun.rewrite_prompt == "다시 써라"
        assert result.body == "본문"
        assert result.changed is False

    def test_watch_promise_guard_rerun_travels_through_pipeline(self) -> None:
        pipeline = GuardPipeline([WatchPromiseGuard()])
        result = pipeline.run("지켜보다가 끝나면 보고하겠습니다.", GuardContext())
        assert result.rerun is not None
        assert result.rerun.guard_name == "watch_promise"




class TestConfiguredLineDropGuard:
    def test_기본값_빈_목록이면_아무것도_지우지_않는다(self) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        guard = ConfiguredLineDropGuard(RuntimeSettings())
        body = "본문\n\n테스트 안내가 켜져 있습니다\n"
        result = guard.apply(body, GuardContext())
        assert result.changed is False
        assert result.body == body

    def test_설정된_문구로_시작하는_줄을_지운다(self) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        settings = RuntimeSettings().override(
            {"dropped_line_heads": ["테스트 안내가 켜져 있습니다"]}
        )
        guard = ConfiguredLineDropGuard(settings)
        body = "본문입니다.\n\n테스트 안내가 켜져 있습니다 — 자세한 내용은 여기.\n"
        result = guard.apply(body, GuardContext())
        assert result.changed is True
        assert result.body == "본문입니다."
        assert result.detail["dropped"] == ["테스트 안내가 켜져 있습니다"]

    def test_앞에_붙는_대시를_함께_지운다(self) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        settings = RuntimeSettings().override(
            {"dropped_line_heads": ["테스트 안내가 켜져 있습니다"]}
        )
        guard = ConfiguredLineDropGuard(settings)
        body = "본문입니다.\n\n— 테스트 안내가 켜져 있습니다\n"
        result = guard.apply(body, GuardContext())
        assert result.changed is True
        assert result.body == "본문입니다."

    def test_문장_중간에_섞인_경우는_지우지_않는다(self) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        settings = RuntimeSettings().override(
            {"dropped_line_heads": ["테스트 안내가 켜져 있습니다"]}
        )
        guard = ConfiguredLineDropGuard(settings)
        body = "누군가 테스트 안내가 켜져 있습니다 라고 인용했습니다."
        result = guard.apply(body, GuardContext())
        assert result.changed is False
        assert result.body == body

    def test_여러_문구_중_하나만_있어도_지운다(self) -> None:
        from slack_cli_agent.guard.dropline import ConfiguredLineDropGuard

        settings = RuntimeSettings().override(
            {"dropped_line_heads": ["문구1", "문구2"]}
        )
        guard = ConfiguredLineDropGuard(settings)
        body = "본문.\n\n문구2 — 부가 설명\n"
        result = guard.apply(body, GuardContext())
        assert result.changed is True
        assert result.body == "본문."
        assert result.detail["dropped"] == ["문구2"]




class _가짜봇판정:
    def __init__(self, bots: set[str], names: dict[str, str] | None = None) -> None:
        self._bots = bots
        self._names = names or {}
        self.calls: list[str] = []

    def is_bot(self, user_id: str) -> bool:
        self.calls.append(user_id)
        return user_id in self._bots

    def display_name(self, user_id: str) -> str:
        return self._names.get(user_id, "")


class Test봇_멘션을_지운다:
    """A <@U...> of another bot in a reply wakes that bot.

    app_mention does not filter bot_id, so it must be blocked on the sending side or two bots wake each other forever.
    """

    def _guard(self, bots: set[str], names: dict[str, str] | None = None):
        from slack_cli_agent.guard.mentions import BotMentionGuard

        판정 = _가짜봇판정(bots, names)
        return BotMentionGuard(is_bot=판정.is_bot, display_name=판정.display_name), 판정

    def test_봇_멘션은_표시_이름_평문으로_바뀐다(self) -> None:
        guard, _ = self._guard({"U0REI"}, {"U0REI": "레이"})

        result = guard.apply("<@U0REI> 에게 물어보세요", GuardContext())

        assert result.body == "레이 에게 물어보세요"
        assert result.changed is True
        assert result.detail == {"targets": ["U0REI"]}

    def test_사람_멘션은_그대로_둔다(self) -> None:
        """Mentioning people is a feature: PlainMentionGuard deliberately turns @name into a mention,
        so reverting it here would kill that.
        """
        guard, _ = self._guard({"U0REI"})

        result = guard.apply("<@U0HUMAN> 확인 부탁드립니다", GuardContext())

        assert result.body == "<@U0HUMAN> 확인 부탁드립니다"
        assert result.changed is False

    def test_표시_이름을_모르면_멘션만_지운다(self) -> None:
        guard, _ = self._guard({"U0REI"})

        result = guard.apply("먼저 <@U0REI> 를 부르세요", GuardContext())

        assert "<@" not in result.body
        assert result.changed is True

    def test_이름이_붙은_멘션_형식도_바꾼다(self) -> None:
        """Slack also sends <@U123|display name>; missing that form lets the loop run."""
        guard, _ = self._guard({"U0REI"}, {"U0REI": "레이"})

        result = guard.apply("<@U0REI|rei> 확인", GuardContext())

        assert result.body == "레이 확인"

    def test_코드_안의_멘션은_안_건드린다(self) -> None:
        guard, _ = self._guard({"U0REI"}, {"U0REI": "레이"})

        body = "이렇게 씁니다 : `<@U0REI>`"
        result = guard.apply(body, GuardContext())

        assert result.body == body
        assert result.changed is False

    def test_같은_봇을_여러_번_불러도_조회는_한_번이다(self) -> None:
        guard, 판정 = self._guard({"U0REI"}, {"U0REI": "레이"})

        guard.apply("<@U0REI> 와 <@U0REI>", GuardContext())

        assert 판정.calls == ["U0REI"]

    def test_봇이_없으면_본문이_그대로다(self) -> None:
        guard, _ = self._guard(set())

        result = guard.apply("그냥 답", GuardContext())

        assert result.changed is False


class Test봇_호출을_허용한_채널:
    """Plain names neither link nor notify, so a real mention is needed.
    The loop closes when the reply re-calls the bot that asked, so only that branch is cut.
    """

    def _guard(self, allowed: bool):
        from slack_cli_agent.guard.mentions import BotMentionGuard

        return BotMentionGuard(
            is_bot=lambda uid: uid.startswith("UB"),
            display_name=lambda uid: {"UBASKER": "아스카", "UBOTHER": "레이"}[uid],
            allowed_in=lambda channel: allowed,
        )

    def test_다른_봇_멘션은_남는다(self) -> None:
        guard = self._guard(allowed=True)

        result = guard.apply(
            "<@UBOTHER> 조사 부탁드립니다",
            GuardContext(channel="C1", asker_id="U0HUMAN"),
        )

        assert result.body == "<@UBOTHER> 조사 부탁드립니다"
        assert result.changed is False

    def test_물어본_봇_멘션은_지운다(self) -> None:
        """Leaving this branch lets the bot wake again and the bots keep waking each other."""
        guard = self._guard(allowed=True)

        result = guard.apply(
            "<@UBASKER> 확인했습니다",
            GuardContext(channel="C1", asker_id="UBASKER"),
        )

        assert result.body == "아스카 확인했습니다"
        assert result.detail == {"targets": ["UBASKER"]}

    def test_끄면_모든_봇_멘션을_지운다(self) -> None:
        guard = self._guard(allowed=False)

        result = guard.apply(
            "<@UBOTHER> 부탁드립니다",
            GuardContext(channel="C1", asker_id="U0HUMAN"),
        )

        assert result.body == "레이 부탁드립니다"

    def test_설정_조회가_실패하면_지운다(self) -> None:
        from slack_cli_agent.guard.mentions import BotMentionGuard

        def raises(channel: str) -> bool:
            raise RuntimeError("설정 파일 없음")

        guard = BotMentionGuard(
            is_bot=lambda uid: True, display_name=lambda uid: "레이", allowed_in=raises
        )

        result = guard.apply("<@UBOTHER> 부탁", GuardContext(channel="C1"))

        assert result.body == "레이 부탁"


class Test코드_구간_보호가_안_샌다:
    """Mentions written as examples inside code spans must not be rewritten into real mentions."""

    def _guard(self):
        from slack_cli_agent.guard.mentions import BotMentionGuard

        return BotMentionGuard(is_bot=lambda uid: True, display_name=lambda uid: "레이")

    @pytest.mark.parametrize(
        "본문",
        [
            "`<@U0REI>`",
            "``<@U0REI>``",
            "```<@U0REI>```",
            "```\n<@U0REI>\n```",
            "````<@U0REI>````",
        ],
    )
    def test_백틱_개수와_무관하게_보호된다(self, 본문: str) -> None:
        """Markdown closes a code span with an equal-length backtick run; handling only single and triple
        leaves the inside of longer runs rewritten.
        """
        result = self._guard().apply(본문, GuardContext())

        assert result.body == 본문
        assert result.changed is False

    def test_여는_백틱과_닫는_백틱_수가_다르면_코드_구간이_아니다(self) -> None:
        """A backtick run of a different length opens no code span; treating it as one would hide a real mention
        and skip the guard entirely.
        """
        result = self._guard().apply("````<@U0REI> ```", GuardContext())

        assert "레이" in result.body
        assert "<@U0REI>" not in result.body

    def test_본문에_구분자로_쓰는_문자가_있어도_안_깨진다(self) -> None:
        """If the placeholder used for stashed code spans already appears in the body, the restore step reads it
        as a span index: it raises when no spans exist, or swaps in a wrong fragment.
        """
        본문 = "표식 \x000\x00 과 `코드` 와 <@U0REI>"

        result = self._guard().apply(본문, GuardContext())

        assert "\x000\x00" in result.body
        assert "`코드`" in result.body
        assert "레이" in result.body

    def test_평문_멘션_가드도_같은_보호를_받는다(self) -> None:
        guard = PlainMentionGuard()

        result = guard.apply("``@레이``", GuardContext(mention_names={"레이": "U0REI"}))

        assert result.body == "``@레이``"
