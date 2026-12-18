"""Assembly of the shadow evaluation runners and their read-only turn."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ...auth.principal import Principal, TrustLevel
from ...config.channel import channel_is_rich
from ...config.channel import channel_slug as slug_for
from ...engine.base import CallOrigin, EngineRequest
from ...engine.tool_selection import ToolSelection
from ...observability.model_cost import record_engine_spend
from ...plugin.hooks import background_runners
from ...prompt.sections import CompositionContext
from ...shadow.service import ShadowPlugin, ShadowService, TurnResult, shadow_pairs, tool_calls_in
from ...shadow.store import ShadowStore
from ..periodic import PeriodicRunner

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger("slack_cli_agent.core.application")


class ShadowWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def runners(self) -> list[PeriodicRunner]:
        """Shadow evaluation: mirrors questions from each channel's
        `shadow_source` into it and answers them blind. Its engine turns wait
        for the same slots as requests, like a plugin job."""
        app = self._app
        owner = app._owner_client

        def source_api(method: str, **params: Any) -> Any:
            return owner.api_call(method, params=params).data

        def post(channel: str, thread_ts: str | None, text: str) -> str | None:
            rich = channel_is_rich(app._channels.get(channel))
            return app.publisher().post(channel, thread_ts or "", text, rich)

        def judge_enabled(channel: str) -> bool:
            config = app._channels.get(channel)
            return bool(config and config.extra.get("shadow_judge"))

        service = ShadowService(
            store=ShadowStore(app._database),
            source_api=source_api if owner is not None else None,
            post=post,
            run_turn=self.turn,
            pairs=lambda: shadow_pairs(app._channels.all()),
            judge_enabled=judge_enabled,
            name_of=app.user_namer(),
            audit=app.audit().record,
            requests_path=app._profile.paths.root / "shadow_requests.json",
            bot_name=app._profile.display_name,
            is_self=lambda m: bool(m.get("user")) and m.get("user") == app.identity.user_id,
            max_parallel=app._settings.max_concurrent,
        )
        return background_runners(
            [ShadowPlugin(service)],
            "worker",
            app.concurrency_slots(),
            app._settings.request_timeout_sec,
        )

    def turn(self, prompt: str, channel: str, request_id: str) -> TurnResult:
        """A read-only turn for someone who is not the owner: the question's
        author is a stranger in the source channel, and the answer must not
        reach what only the owner may see."""
        app = self._app
        principal = Principal(user_id="", channel=channel, trust=TrustLevel.GENERAL, is_direct_message=False)
        config = app._channels.get(channel)
        system_prompt = app._composer().compose(
            CompositionContext(
                principal=principal,
                prompt=prompt,
                channel_mode=config.mode if config else "default",
                channel_slug=slug_for(channel, config),
                is_rich=channel_is_rich(config),
                chat_level=config.chat if config else "normal",
            )
        )
        tools = ToolSelection.from_names(app.tool_policy().tool_list_for(principal, prompt=prompt, readonly=True))
        response = app.engine_invoker.invoke(
            EngineRequest(
                prompt=prompt,
                system_prompt=system_prompt,
                session_id=None,
                resume=False,
                model=app.access_policy.model_for(principal),
                # Not the prompt: it carries the source question and thread replies,
                # and a third party's "ultrathink" would raise the effort.
                effort=app.access_policy.effort_for(principal, ""),
                workdir=app._profile.work_root,
                tools=tools,
                requirements=app.execution_policy.requirements_for(config=config, tools=tools),
                request_id=request_id,
                readable_dirs=app.readable_dirs,
                trust_level=TrustLevel.GENERAL,
            ),
            CallOrigin.BACKGROUND,
        )
        # Shadow answers and judgements spend tokens with no request row of
        # their own; the per-model rollup reads this one instead.
        record_engine_spend(app.audit().record, response, purpose="shadow_turn", channel=channel)
        calls = None
        if response.ok and response.session_id:
            reader: Any = app.transcript_reader(response.engine)
            find = getattr(reader, "find_transcript_path", None) or getattr(reader, "transcript_path", None)
            calls = tool_calls_in(find(response.session_id) if find else None)
        return TurnResult(ok=response.ok, body=response.body, tool_calls=calls)
