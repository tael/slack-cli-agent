from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.disk_section import GIB, LOW_DISK_BYTES, DiskSpaceSection
from slack_cli_agent.prompt.sections import CompositionContext


def _ctx(**kw: object) -> CompositionContext:
    principal = Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    return CompositionContext(principal=principal, **kw)  # type: ignore[arg-type]


def _section(free: int) -> DiskSpaceSection:
    return DiskSpaceSection(Path("/nonexistent/work"), free_bytes=lambda _p: free)


def test_low_disk_note_carries_free_space_and_the_check_before_installs() -> None:
    section = _section(3 * GIB)
    assert section.applies_to(_ctx())
    text = section.render(_ctx())
    assert "3.0GiB" in text
    assert "df -h" in text
    assert "설치" in text and "빌드" in text


def test_enough_disk_adds_nothing() -> None:
    assert not _section(LOW_DISK_BYTES).applies_to(_ctx())
    assert not _section(50 * GIB).applies_to(_ctx())


def test_unreadable_disk_adds_nothing() -> None:
    def boom(_p: Path) -> int:
        raise OSError

    assert not DiskSpaceSection(Path("/x"), free_bytes=boom).applies_to(_ctx())


def test_unmounted_work_root_falls_back_to_a_parent() -> None:
    assert DiskSpaceSection(Path("/nonexistent/a/b"), threshold=1 << 62).applies_to(_ctx())
