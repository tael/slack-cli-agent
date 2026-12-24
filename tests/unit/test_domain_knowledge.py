
from __future__ import annotations

from pathlib import Path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.turn_composition import domain_applies
from slack_cli_agent.prompt.knowledge import KnowledgeLoader

MINIMAL_PROFILE = {
    "name": "example",
    "primary_engine": {
        "type": "claude",
        "binary": "claude",
        "model": "sonnet",
        "model_owner": "opus",
    },
    "owner_user_id": "U_OWNER",
    "troubleshoot_channel": "C_TROUBLE",
}


class TestDomainLoadCondition:
    def test_does_not_load_without_workdir(self) -> None:
        assert domain_applies(None, Path("/Users/x")) is False

    def test_does_not_load_when_workdir_is_under_home(self) -> None:
        home = Path("/Users/x")
        assert domain_applies(home / "bot" / "chat", home) is False

    def test_loads_when_workdir_is_outside_home(self) -> None:
        assert domain_applies(Path("/srv/repo"), Path("/Users/x")) is True


class TestProfileDomainFile:
    def test_reads_domain_file_and_sets_it_as_path(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "domain_file": str(tmp_path / "AGENTS.md")})
        assert profile.domain_file == tmp_path / "AGENTS.md"

    def test_none_without_domain_file(self) -> None:
        assert Profile.from_dict(MINIMAL_PROFILE).domain_file is None

    def test_it_expands_a_tilde_path(self) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "domain_file": "~/Jobs/AGENTS.md"})
        assert profile.domain_file is not None
        assert profile.domain_file.is_absolute()


class TestProfileLightWorkdir:
    """Lightweight workdir for non-owner turns in light_context channels; None disables it."""

    def test_reads_light_workdir_and_sets_it_as_a_path(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "light_workdir": str(tmp_path / "light")})
        assert profile.light_workdir == tmp_path / "light"

    def test_without_light_workdir_it_is_none(self) -> None:
        assert Profile.from_dict(MINIMAL_PROFILE).light_workdir is None

    def test_it_expands_a_tilde_path(self) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "light_workdir": "~/light"})
        assert profile.light_workdir is not None
        assert profile.light_workdir.is_absolute()


class TestDomainKnowledgeLoading:
    def _loader(self, tmp_path: Path, *, with_domain: bool) -> KnowledgeLoader:
        persona = tmp_path / "PERSONA.md"
        persona.write_text("나는 구치파치다.", encoding="utf-8")
        domain = None
        if with_domain:
            domain = tmp_path / "AGENTS.md"
            domain.write_text("MASTER_ORDER 는 정산 기준 주문이다.", encoding="utf-8")
        return KnowledgeLoader(persona, tmp_path / "knowledge", domain_file=domain)

    def test_attached_when_the_domain_file_is_configured_and_the_flag_is_on(self, tmp_path: Path) -> None:
        text = self._loader(tmp_path, with_domain=True).persona_text(include_domain=True)
        assert "MASTER_ORDER" in text
        assert "구치파치" in text

    def test_domain_is_dropped_when_the_flag_is_off(self, tmp_path: Path) -> None:
        text = self._loader(tmp_path, with_domain=True).persona_text(include_domain=False)
        assert "MASTER_ORDER" not in text

    def test_without_a_domain_file_only_the_persona_appears_even_if_the_flag_is_on(self, tmp_path: Path) -> None:
        text = self._loader(tmp_path, with_domain=False).persona_text(include_domain=True)
        assert "MASTER_ORDER" not in text
        assert "구치파치" in text
