"""SelfConfigSection: the owner's turn is told where this bot's own settings are.

The model setting lives in the profile file, outside the state dir, so the turn
must not look only inside the state dir.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import CompositionContext
from slack_cli_agent.prompt.self_config_sections import SelfConfigDetailSection, SelfConfigSection


def _profile(tmp: Path) -> Profile:
    data = {
        "name": "asuka",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        "owner_user_id": "U_OWNER",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp / ".asuka"),
    }
    return replace(Profile.from_dict(data), source_file=tmp / "profiles" / "asuka.json")


def _ctx(trust: TrustLevel, **kw: object) -> CompositionContext:
    principal = Principal(user_id="U_OWNER", channel="C1", trust=trust, is_direct_message=False)
    return CompositionContext(principal=principal, **kw)  # type: ignore[arg-type]


def test_owner_turn_names_profile_file_and_model_key(tmp_path: Path) -> None:
    section = SelfConfigDetailSection(_profile(tmp_path))
    ctx = _ctx(TrustLevel.OWNER)
    assert section.applies_to(ctx)
    text = section.render(ctx)
    assert str(tmp_path / "profiles" / "asuka.json") in text
    assert "primary_engine.model" in text
    assert "claude-sonnet-5" in text
    assert str(tmp_path / ".asuka" / "channels.json") in text


def test_restart_goes_through_apply_request_marker(tmp_path: Path) -> None:
    text = SelfConfigSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert str(tmp_path / ".asuka" / "apply-request") in text
    assert "$TURN_ID" in text


def test_not_shown_to_non_owner(tmp_path: Path) -> None:
    section = SelfConfigSection(_profile(tmp_path))
    assert not section.applies_to(_ctx(TrustLevel.GENERAL))


def test_not_shown_on_aside_turn(tmp_path: Path) -> None:
    section = SelfConfigSection(_profile(tmp_path))
    assert not section.applies_to(_ctx(TrustLevel.OWNER, postmortem=True))


def test_restart_caution_defaults_to_no_service_manager_name(tmp_path: Path) -> None:
    text = SelfConfigSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert "launchctl" not in text
    assert "교착" in text


def test_restart_caution_comes_from_profile(tmp_path: Path) -> None:
    caution = "launchctl 로 자기 서비스를 내리지 않는다 (지금 턴이 끝나길 기다리며 교착된다)."
    profile = replace(_profile(tmp_path), self_restart_caution=caution)
    text = SelfConfigSection(profile).render(_ctx(TrustLevel.OWNER))
    assert f"- 재기동 : {caution} printf" in text


def test_restart_caution_parsed_from_profile_json(tmp_path: Path) -> None:
    from slack_cli_agent.config.profile import KNOWN_KEYS

    data = {
        "name": "asuka",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
        "owner_user_id": "U_OWNER",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / ".asuka"),
        "self_restart_caution": "systemctl 로 내리지 않는다.",
    }
    assert "self_restart_caution" in KNOWN_KEYS
    assert Profile.from_dict(data).self_restart_caution == "systemctl 로 내리지 않는다."


def test_persona_is_marked_as_reread_every_turn(tmp_path: Path) -> None:
    text = SelfConfigDetailSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert "PERSONA.md 는 턴마다 다시 읽으므로 재기동이 필요 없다" in text


def test_code_dir_is_named_outside_site_packages(tmp_path: Path, monkeypatch) -> None:
    from slack_cli_agent.prompt import self_config_sections as sections

    monkeypatch.setattr(sections, "_package_dir", lambda: tmp_path / "repo" / "src" / "pkg")
    text = SelfConfigDetailSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert f"- 이 봇의 코드 : {tmp_path / 'repo' / 'src' / 'pkg'}." in text


def test_code_dir_is_left_out_for_site_packages_copy(tmp_path: Path, monkeypatch) -> None:
    from slack_cli_agent.prompt import self_config_sections as sections

    monkeypatch.setattr(sections, "_package_dir", lambda: None)
    text = SelfConfigDetailSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert "이 봇의 코드" not in text


def test_package_dir_skips_site_packages(monkeypatch) -> None:
    from slack_cli_agent.prompt import self_config_sections as sections

    monkeypatch.setattr(
        sections, "__file__", "/v/lib/python3.12/site-packages/slack_cli_agent/prompt/self_config_sections.py",
    )
    assert sections._package_dir() is None
    monkeypatch.setattr(
        sections, "__file__", "/r/src/slack_cli_agent/prompt/self_config_sections.py",
    )
    assert sections._package_dir() == Path("/r/src/slack_cli_agent")


def test_running_commit_points_at_the_worker_boot_record(tmp_path: Path) -> None:
    # Without a named source, a turn asking which commit is live reads the
    # installed package under the venv, which shows files on disk, not loaded code.
    text = SelfConfigDetailSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    line = next(line for line in text.splitlines() if "worker.boot.json" in line)
    assert str(tmp_path / ".asuka" / "worker.boot.json") in line
    assert str(tmp_path / ".asuka" / "ingress.boot.json") in line
    for key in ("head", "started_at", "dirty"):
        assert key in line, key


@pytest.mark.parametrize("prompt", [
    "모델 바꿔", "설정 확인해", "이 채널은 조용히", "페르소나 고쳐", "프롬프트 덮어써",
    "재기동해", "배포됐어?", "커밋이 뭐야", "버전 알려줘", "Restart please",
])
def test_detail_rides_a_request_about_the_bot(tmp_path: Path, prompt: str) -> None:
    section = SelfConfigDetailSection(_profile(tmp_path))
    assert section.applies_to(_ctx(TrustLevel.OWNER, prompt=prompt, request_header=True))


def test_detail_is_left_out_of_an_unrelated_request(tmp_path: Path) -> None:
    section = SelfConfigDetailSection(_profile(tmp_path))
    assert not section.applies_to(_ctx(TrustLevel.OWNER, prompt="내일 날씨 알려줘", request_header=True))


def test_detail_stays_owner_only_and_off_aside_turns(tmp_path: Path) -> None:
    section = SelfConfigDetailSection(_profile(tmp_path))
    asked = {"prompt": "모델 바꿔", "request_header": True}
    assert not section.applies_to(_ctx(TrustLevel.GENERAL, **asked))
    assert not section.applies_to(_ctx(TrustLevel.OWNER, postmortem=True, **asked))


def test_detail_is_always_there_without_a_request_header(tmp_path: Path) -> None:
    # It lands in the system prompt then, which must not follow the message.
    section = SelfConfigDetailSection(_profile(tmp_path))
    assert section.applies_to(_ctx(TrustLevel.OWNER, prompt="내일 날씨 알려줘"))


def test_fixed_note_names_the_header_and_the_profile(tmp_path: Path) -> None:
    text = SelfConfigSection(_profile(tmp_path)).render(_ctx(TrustLevel.OWNER))
    assert "요청 헤더" in text
    assert str(tmp_path / "profiles" / "asuka.json") in text
    assert "primary_engine.model" not in text


def test_detail_moves_to_the_header_and_leaves_the_system_prompt_alone(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    composer = SystemPromptComposer(
        PromptLibrary(tmp_path / "prompts"),
        KnowledgeLoader(tmp_path / "PERSONA.md", tmp_path / "knowledge"),
        [SelfConfigSection(profile), SelfConfigDetailSection(profile)],
    )
    asked = _ctx(TrustLevel.OWNER, prompt="모델 바꿔", request_header=True)
    other = replace(asked, prompt="안녕")
    assert composer.compose(asked) == composer.compose(other)
    assert "primary_engine.model" not in composer.compose(asked)
    assert "primary_engine.model" in composer.request_header(asked)
    assert "primary_engine.model" not in composer.request_header(other)
