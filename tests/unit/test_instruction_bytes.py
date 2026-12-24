"""The production assembled instructions, byte for byte."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.prompt.sections import CompositionContext

#: sha256 of the production assembled instructions.
#: Change it deliberately when a change edits the instructions.
GOLDEN = {
    "owner-chat": "24fb02960b88d46a7bb5b6875e70024e99e5136ad1d10f66bdde4f741d812491",
    "owner-work": "24fb02960b88d46a7bb5b6875e70024e99e5136ad1d10f66bdde4f741d812491",
    "read-work": "fbffc4de72033ab3f73afa680b33c8081e2c171ce6ae94d6329d7824f6a2a20b",
}


class TestInstructionBytes:
    OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    READER = Principal(user_id="U_X", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)

    def _digest(self, tmp_path: Path, principal: Principal, mode: str, tier: str) -> str:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        try:
            ctx = CompositionContext(
                principal=principal, channel_mode=mode, channel="C1", chat_level="normal",
                turn_tier=tier, request_header=True, watch_out_dir="/fixed/watch-out",
                prompt="안녕", thread_ts="1.1", watch_run_id="run-1", delegation=True,
            )
            text = app._composer().compose(ctx)
        finally:
            app.close()
        text = text.replace(str(tmp_path), "<TMP>")
        from slack_cli_agent.prompt import self_config_sections

        code_dir = self_config_sections._package_dir()
        if code_dir is not None:
            text = text.replace(str(code_dir), "<PKG>")
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @pytest.mark.parametrize(("name", "who", "mode", "tier"), [
        ("owner-chat", "OWNER", "chat", "owner"),
        ("owner-work", "OWNER", "work", "owner"),
        ("read-work", "READER", "work", "read"),
    ])
    def test_ops_assembly_guideline_is_same_as_before_change(
        self, tmp_path: Path, name: str, who: str, mode: str, tier: str
    ) -> None:
        digest = self._digest(tmp_path, getattr(self, who), mode, tier)
        assert digest == GOLDEN[name], f"{name}: {digest}"
