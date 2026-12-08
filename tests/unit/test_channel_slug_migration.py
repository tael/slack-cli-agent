"""Knowledge and archives follow a channel when its slug changes.

The slug is the channel ID until the channel is registered in channels.json;
after that it becomes the name, and files under the ID would silently go unread.
"""

from __future__ import annotations

import fcntl
import json
from pathlib import Path

import pytest

from slack_cli_agent.config import channel as channel_module
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.slug_migration import ChannelSlugMigrator


@pytest.fixture
def state(tmp_path):
    knowledge = tmp_path / "persona" / "knowledge"
    learned = tmp_path / "persona" / "learned"
    responses = tmp_path / "responses"
    for path in (knowledge, learned, responses):
        path.mkdir(parents=True)
    return knowledge, learned, responses


@pytest.fixture
def relocation(state):
    knowledge, learned, responses = state
    return ChannelSlugMigrator(file_dirs=(knowledge, learned), tree_roots=(responses,))


class TestKnowledgeFileMove:
    def test_channel_id_file_is_moved_to_the_new_slug(self, state, relocation) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")

        relocation.migrate("C1", "테스트")

        assert (learned / "테스트.md").read_text(encoding="utf-8") == "배운 것"
        assert not (learned / "C1.md").exists()

    def test_old_slug_title_inside_file_is_also_changed(self, state, relocation) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text(
            "# C1\n\n## 대화에서 배운 것\n\n### C1\n- C1 에서 확인한 것\n",
            encoding="utf-8",
        )

        relocation.migrate("C1", "테스트")

        body = (learned / "테스트.md").read_text(encoding="utf-8")
        assert body.startswith("# 테스트\n")
        assert "### 테스트\n" in body
        assert "- C1 에서 확인한 것" in body

    def test_moves_multiple_directories_together(self, state, relocation) -> None:
        knowledge, learned, _ = state
        (knowledge / "C1.md").write_text("사람이 쓴 것", encoding="utf-8")
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")

        relocation.migrate("C1", "테스트")

        assert (knowledge / "테스트.md").exists()
        assert (learned / "테스트.md").exists()

    def test_if_the_target_already_exists_it_warns_without_overwriting(self, state, relocation, caplog) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text("옛 것", encoding="utf-8")
        (learned / "테스트.md").write_text("새 것", encoding="utf-8")

        with caplog.at_level("WARNING"):
            relocation.migrate("C1", "테스트")

        assert (learned / "테스트.md").read_text(encoding="utf-8") == "새 것"
        assert (learned / "C1.md").read_text(encoding="utf-8") == "옛 것"
        assert "C1" in caplog.text

    def test_nothing_to_relocate_means_nothing_happens(self, state, relocation) -> None:
        _, learned, _ = state
        relocation.migrate("C1", "테스트")
        assert list(learned.iterdir()) == []

    def test_same_slug_is_left_alone(self, state, relocation) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text("그대로", encoding="utf-8")

        relocation.migrate("C1", "C1")

        assert (learned / "C1.md").read_text(encoding="utf-8") == "그대로"


class TestResponseArchiveMove:
    def test_channel_id_directory_is_moved_to_the_new_slug(self, state, relocation) -> None:
        _, _, responses = state
        (responses / "C1").mkdir()
        (responses / "C1" / "2026-09-20.md").write_text("응답", encoding="utf-8")

        relocation.migrate("C1", "테스트")

        assert (responses / "테스트" / "2026-09-20.md").read_text(encoding="utf-8") == "응답"
        assert not (responses / "C1").exists()

    def test_if_target_directory_exists_only_non_overlapping_dates_are_moved(self, state, relocation, caplog) -> None:
        _, _, responses = state
        (responses / "C1").mkdir()
        (responses / "C1" / "2026-09-20.md").write_text("옛 날", encoding="utf-8")
        (responses / "C1" / "2026-09-21.md").write_text("겹치는 날 옛 것", encoding="utf-8")
        (responses / "테스트").mkdir()
        (responses / "테스트" / "2026-09-21.md").write_text("겹치는 날 새 것", encoding="utf-8")

        with caplog.at_level("WARNING"):
            relocation.migrate("C1", "테스트")

        assert (responses / "테스트" / "2026-09-20.md").read_text(encoding="utf-8") == "옛 날"
        assert (responses / "테스트" / "2026-09-21.md").read_text(encoding="utf-8") == "겹치는 날 새 것"
        assert (responses / "C1" / "2026-09-21.md").exists()
        assert "2026-09-21" in caplog.text


class TestRegistryTriggersMigration:

    @pytest.fixture
    def config_file(self, tmp_path):
        return tmp_path / "channels.json"

    @staticmethod
    def _record(config_file, content):
        config_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")

    def test_registering_name_moves_knowledge_along(self, state, relocation, config_file) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=relocation.migrate)
        registry.all()

        registry.update("C1", {"name": "테스트"})

        assert (learned / "테스트.md").exists()
        assert not (learned / "C1.md").exists()

    def test_old_name_knowledge_follows_when_name_changes(self, state, relocation, config_file) -> None:
        _, learned, _ = state
        (learned / "옛이름.md").write_text("배운 것", encoding="utf-8")
        self._record(config_file, {"C1": {"name": "옛이름"}})
        registry = ChannelRegistry(config_file, on_slug_change=relocation.migrate)
        registry.all()

        registry.update("C1", {"name": "새이름"})

        assert (learned / "새이름.md").exists()

    def test_unregistering_the_channel_reverts_to_channel_id(self, state, relocation, config_file) -> None:
        _, learned, _ = state
        (learned / "테스트.md").write_text("배운 것", encoding="utf-8")
        self._record(config_file, {"C1": {"name": "테스트"}})
        registry = ChannelRegistry(config_file, on_slug_change=relocation.migrate)
        registry.all()

        registry.remove("C1")

        assert (learned / "C1.md").exists()

    def test_hand_edited_registration_is_also_moved_on_reread(self, state, relocation, config_file) -> None:
        _, learned, _ = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=relocation.migrate)
        registry.all()

        self._record(config_file, {"C1": {"name": "테스트"}})
        registry._mtime = -1.0
        registry.all()

        assert (learned / "테스트.md").exists()

    def test_new_process_clears_leftover_channel_id_file(self, state, relocation, config_file) -> None:
        _, learned, _ = state
        (learned / "C0EXAMPLE01.md").write_text("배운 것", encoding="utf-8")
        self._record(config_file, {"C0EXAMPLE01": {"name": "테스트"}})

        ChannelRegistry(config_file, on_slug_change=relocation.migrate).all()

        assert (learned / "테스트.md").exists()

    def test_if_nothing_changed_it_does_not_call(self, config_file) -> None:
        invoked_thing: list[tuple[str, str]] = []
        self._record(config_file, {"C1": {"name": "테스트"}})
        registry = ChannelRegistry(config_file, on_slug_change=lambda old, new: invoked_thing.append((old, new)))
        registry.all()
        invoked_thing.clear()

        registry.update("C1", {"chat": "quiet"})
        registry._mtime = -1.0
        registry.all()

        assert invoked_thing == []

    def test_dm_not_relocated_even_when_config_appears(self, config_file) -> None:
        invoked_thing: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=lambda old, new: invoked_thing.append((old, new)))
        registry.all()

        registry.update("D1", {"name": "누구와의대화"})

        assert invoked_thing == []


class TestTwoProcessContention:
    """worker and ingress each re-reading the registry would migrate twice.

    The lock in `channel.py` only works within one process.
    """

    def test_if_another_process_is_relocating_it_does_not_touch_and_reports_failure(self, state, tmp_path) -> None:
        knowledge, learned, responses = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        lock = tmp_path / "slug-migration.lock"
        relocation = ChannelSlugMigrator(
            file_dirs=(knowledge, learned),
            tree_roots=(responses,),
            lock_path=lock,
            lock_timeout=0.05,
        )

        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "w") as others_hand:
            fcntl.flock(others_hand, fcntl.LOCK_EX)
            result = relocation.migrate("C1", "테스트")

        assert result is False
        assert (learned / "C1.md").exists()
        assert not (learned / "테스트.md").exists()

    def test_fails_without_moving_when_cannot_open_lock_file(self, state, tmp_path, caplog) -> None:
        # A broken state dir means no lock; treat open failure as not acquired.
        knowledge, learned, responses = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        blocked_spot = tmp_path / "막힌곳"
        blocked_spot.write_text("디렉터리가 아니다", encoding="utf-8")
        relocation = ChannelSlugMigrator(
            file_dirs=(knowledge, learned),
            tree_roots=(responses,),
            lock_path=blocked_spot / "slug-migration.lock",
            lock_timeout=0.05,
        )

        with caplog.at_level("WARNING"):
            result = relocation.migrate("C1", "테스트")

        assert result is False
        assert (learned / "C1.md").exists()
        assert not (learned / "테스트.md").exists()

    def test_when_the_lock_is_empty_it_moves_as_usual(self, state, tmp_path) -> None:
        knowledge, learned, responses = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        relocation = ChannelSlugMigrator(
            file_dirs=(knowledge, learned),
            tree_roots=(responses,),
            lock_path=tmp_path / "slug-migration.lock",
        )

        assert relocation.migrate("C1", "테스트") is True
        assert (learned / "테스트.md").exists()

    def test_source_directory_vanishing_mid_relocation_raises_no_exception(
        self, state, relocation, monkeypatch
    ) -> None:
        _, _, responses = state
        (responses / "C1").mkdir()
        (responses / "C1" / "2026-09-20.md").write_text("응답", encoding="utf-8")
        (responses / "테스트").mkdir()

        original = Path.iterdir

        def vanishes(self):
            if self.name == "C1":
                raise FileNotFoundError(2, "No such file or directory", str(self))
            return original(self)

        monkeypatch.setattr(Path, "iterdir", vanishes)

        assert relocation.migrate("C1", "테스트") is False


class TestMigrationFailureIsRetried:
    """Updating the slug first would turn a transient failure into a permanent one.

    The old slug is kept so the next reparse calls the migration again.
    """

    @pytest.fixture
    def config_file(self, tmp_path):
        return tmp_path / "channels.json"

    @staticmethod
    def _record(config_file, content):
        config_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")

    def test_failure_calls_same_relocation_again_on_next_access(self, config_file, monkeypatch) -> None:
        monkeypatch.setattr(channel_module, "SLUG_RETRY_INTERVAL_SEC", 0.0)
        attempt: list[tuple[str, str]] = []
        remaining_failure = [True]

        def callback(old: str, new: str) -> bool:
            attempt.append((old, new))
            if remaining_failure:
                remaining_failure.pop()
                return False
            return True

        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=callback)
        registry.all()

        registry.update("C1", {"name": "테스트"})
        assert attempt == [("C1", "테스트")]

        registry.all()

        assert attempt == [("C1", "테스트"), ("C1", "테스트")]

    def test_success_does_not_call_again(self, config_file) -> None:
        attempt: list[tuple[str, str]] = []

        def callback(old: str, new: str) -> bool:
            attempt.append((old, new))
            return True

        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=callback)
        registry.all()

        registry.update("C1", {"name": "테스트"})
        registry.all()
        registry.all()

        assert attempt == [("C1", "테스트")]

    def test_no_more_calls_after_failed_relocation_ends(
        self, state, config_file, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(channel_module, "SLUG_RETRY_INTERVAL_SEC", 0.0)
        knowledge, learned, responses = state
        (learned / "C1.md").write_text("배운 것", encoding="utf-8")
        lock = tmp_path / "slug-migration.lock"
        relocation = ChannelSlugMigrator(
            file_dirs=(knowledge, learned),
            tree_roots=(responses,),
            lock_path=lock,
            lock_timeout=0.05,
        )
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=relocation.migrate)
        registry.all()

        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "w") as others_hand:
            fcntl.flock(others_hand, fcntl.LOCK_EX)
            registry.update("C1", {"name": "테스트"})
            assert (learned / "C1.md").exists()

        registry.all()

        assert (learned / "테스트.md").exists()


class TestRetryInterval:
    """Repeated failures would retry on every lookup, each waiting on the lock timeout.

    An interval, not an attempt cap, bounds this without making failure permanent.
    """

    @pytest.fixture
    def config_file(self, tmp_path):
        return tmp_path / "channels.json"

    @staticmethod
    def _record(config_file, content):
        config_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def _always_failing_callback(attempt):
        def callback(old: str, new: str) -> bool:
            attempt.append((old, new))
            return False

        return callback

    def test_lookup_within_the_interval_does_not_call_again(self, config_file) -> None:
        attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=self._always_failing_callback(attempt))
        registry.all()

        registry.update("C1", {"name": "테스트"})
        assert attempt == [("C1", "테스트")]

        registry.all()
        registry.is_registered("C1")
        registry.get("C1")

        assert attempt == [("C1", "테스트")]

    def test_after_the_interval_it_calls_again(self, config_file, monkeypatch) -> None:
        clock = [1000.0]
        monkeypatch.setattr(channel_module, "_now", lambda: clock[0])
        attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=self._always_failing_callback(attempt))
        registry.all()

        registry.update("C1", {"name": "테스트"})
        registry.all()
        assert attempt == [("C1", "테스트")]

        clock[0] += channel_module.SLUG_RETRY_INTERVAL_SEC
        registry.all()

        assert attempt == [("C1", "테스트"), ("C1", "테스트")]

    def test_a_failed_relocation_keeps_its_interval_even_if_another_channel_is_added(self, config_file) -> None:
        # Retrying on any file change would defeat the interval; only channels whose slug changed retry.
        attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=self._always_failing_callback(attempt))
        registry.all()

        registry.update("C1", {"name": "테스트"})
        assert attempt == [("C1", "테스트")]

        self._record(config_file, {"C1": {"name": "테스트"}, "C2": {"name": "둘"}})
        registry._mtime = -1.0
        registry.all()

        assert attempt == [("C1", "테스트"), ("C2", "둘")]

    def test_does_not_wait_for_interval_when_slug_changes_again(self, config_file) -> None:
        attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=self._always_failing_callback(attempt))
        registry.all()

        registry.update("C1", {"name": "테스트"})
        registry.update("C1", {"name": "둘째"})

        assert attempt == [("C1", "테스트"), ("C1", "둘째")]

    def test_config_command_keeps_interval_even_when_it_rewrites_file(self, config_file) -> None:
        # Config commands rewrite channels.json; its mtime change must not defeat the interval.
        attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        registry = ChannelRegistry(config_file, on_slug_change=self._always_failing_callback(attempt))
        registry.all()

        registry.update("C1", {"name": "테스트"})
        assert attempt == [("C1", "테스트")]

        registry.update("C1", {"chat": "quiet"})
        registry.update("C1", {"chat": "normal"})

        assert attempt == [("C1", "테스트")]

    def test_shares_the_retry_interval_with_other_processes(self, config_file, monkeypatch) -> None:
        # Per-instance interval state would stack one lock timeout per process; a marker file shares it.
        clock = [1000.0]
        monkeypatch.setattr(channel_module, "_now", lambda: clock[0])
        first_registry_attempt: list[tuple[str, str]] = []
        second_registry_attempt: list[tuple[str, str]] = []
        self._record(config_file, {})
        first_registry = ChannelRegistry(
            config_file, on_slug_change=self._always_failing_callback(first_registry_attempt)
        )
        second_registry = ChannelRegistry(
            config_file, on_slug_change=self._always_failing_callback(second_registry_attempt)
        )
        first_registry.all()
        second_registry.all()

        first_registry.update("C1", {"name": "테스트"})
        second_registry.all()
        assert first_registry_attempt == [("C1", "테스트")]
        assert second_registry_attempt == [("C1", "테스트")]

        clock[0] += channel_module.SLUG_RETRY_INTERVAL_SEC
        first_registry.all()
        second_registry.all()

        assert first_registry_attempt == [("C1", "테스트"), ("C1", "테스트")]
        assert second_registry_attempt == [("C1", "테스트")]
