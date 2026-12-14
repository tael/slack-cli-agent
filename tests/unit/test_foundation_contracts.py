
from __future__ import annotations

import sqlite3

from slack_cli_agent.config.channel import KNOWN_KEYS, ChannelConfig, reply_is_flat
from slack_cli_agent.session.ports import SessionKey, SessionRecord
from slack_cli_agent.session.store import SqliteSessionStore
from slack_cli_agent.storage.schema import MIGRATIONS, SCHEMA_VERSION


class TestTrustGradeDefinitionIsSingle:
    """TrustLevel is defined once; with two definitions, fixing only one silently breaks ordinal comparison."""

    def test_what_engine_uses_and_what_permission_layer_uses_are_same_object(self) -> None:
        from slack_cli_agent.auth.principal import TrustLevel as permission_layer
        from slack_cli_agent.engine.base import TrustLevel as engine  # type: ignore[attr-defined]

        assert engine is permission_layer

    def test_engine_module_has_no_separate_definition(self) -> None:
        from slack_cli_agent.engine import base

        assert "class TrustLevel" not in __import__("inspect").getsource(base)


class TestSessionRuntimeEnvironmentPersists:
    """The execution environment is set per conversation and never narrowed once
    widened, so per-conversation columns are needed.
    """

    def test_it_enters_the_migration_step(self) -> None:
        """Do not pin the version number here: the test would break at every new step for
        reasons unrelated to these columns. Pin the latest version in the one test that
        covers the newest step.
        """
        assert 2 in [step[0] for step in MIGRATIONS]
        assert SCHEMA_VERSION >= 2

    def test_sessions_table_has_an_execution_environment_column(self, database) -> None:
        column_names = {row[1] for row in database.connect().execute("PRAGMA table_info(sessions)")}
        assert {"workdir", "model"} <= column_names

    def test_db_built_with_v1_also_upgrades_to_latest(self, tmp_path) -> None:
        path = tmp_path / "v1.db"
        connection = sqlite3.connect(path)
        for sentence in MIGRATIONS[0][2]:
            connection.execute(sentence)
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
        connection.close()

        from slack_cli_agent.storage.database import Database

        db = Database(path)
        db.migrate()
        column_names = {row[1] for row in db.connect().execute("PRAGMA table_info(sessions)")}
        assert {"workdir", "model"} <= column_names
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_execution_environment_is_saved_and_returned_as_is(self, database) -> None:
        repository = SqliteSessionStore(database)
        key = SessionKey(scope="thread", key="C1:111.1")
        repository.put(
            SessionRecord(
                scope=key.scope,
                key=key.key,
                session_id="s-1",
                engine="claude",
                created_at=100.0,
                last_seen_ts="111.1",
                updated_at=100.0,
                workdir="/tmp/work",
                model="opus",
            )
        )
        record = repository.get(key)
        assert record is not None
        assert record.workdir == "/tmp/work"
        assert record.model == "opus"

    def test_returns_blank_value_when_saved_without_execution_environment(self, database) -> None:
        repository = SqliteSessionStore(database)
        key = SessionKey(scope="thread", key="C1:222.2")
        repository.put(
            SessionRecord(
                scope=key.scope,
                key=key.key,
                session_id="s-2",
                engine="claude",
                created_at=100.0,
                last_seen_ts="222.2",
                updated_at=100.0,
            )
        )
        record = repository.get(key)
        assert record is not None
        assert record.workdir == ""
        assert record.model == ""


class TestChannelSettingsKeysAreCanonicalFields:
    """Channel keys in real use are first-class fields; string-key lookups let typos escape type checking."""

    def test_keys_used_by_source_are_read_as_fields(self) -> None:
        config = ChannelConfig.from_dict(
            "C1",
            {
                "session_scope": "channel",
                "disclose_mechanism": True,
                "skills": True,
                "light_context": True,
                "rich": True,
                "chat": "quiet",
            },
        )
        assert config.session_scope == "channel"
        assert config.disclose_mechanism is True
        assert config.skills is True
        assert config.light_context is True
        assert config.rich is True
        assert config.chat == "quiet"

    def test_default_value_is_same_as_source(self) -> None:
        """rich and progress default on: markdown blocks are standard and rejection falls back to plain text."""
        config = ChannelConfig.from_dict("C1", {})
        assert config.session_scope == "thread"
        assert config.disclose_mechanism is False
        assert config.skills is False
        assert config.light_context is False
        assert config.rich is True
        assert config.progress is True
        assert config.chat == "normal"

    def test_formal_fields_are_removed_from_extra(self) -> None:
        config = ChannelConfig.from_dict("C1", {"rich": True, "chat": "active"})
        assert config.extra == {}

    def test_organization_specific_keys_remain_in_extra(self) -> None:
        """org_admins is company-specific and read by a plugin; it is not a core field."""
        config = ChannelConfig.from_dict("C1", {"org_admins": ["U1"]})
        assert config.extra == {"org_admins": ["U1"]}

    def test_operator_full_key_is_also_read_as_a_field(self) -> None:
        """Off by default, so a normal channel granting Bash by name is blocked at the settings stage."""
        assert "operator_full" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"operator_full": True}).operator_full is True
        assert ChannelConfig.from_dict("C1", {}).operator_full is False
        assert ChannelConfig.from_dict("C1", {"operator_full": True}).extra == {}

    def test_the_progress_display_key_is_also_read_as_a_field(self) -> None:
        """Progress display on/off is a proper field, not extra. Regression: looking up
        disclose_mechanism through extra always judged it off.
        """
        assert "progress" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"progress": True}).progress is True
        assert ChannelConfig.from_dict("C1", {"progress": False}).progress is False
        assert ChannelConfig.from_dict("C1", {"progress": True}).extra == {}

    def test_code_first_key_also_read_as_field(self) -> None:
        """Off by default; only enabled channels are subject to the finish review's
        code_first judgment. A proper field, so preflight catches typos and the value is
        never wrongly judged off.
        """
        assert "code_first" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"code_first": True}).code_first is True
        assert ChannelConfig.from_dict("C1", {}).code_first is False
        assert ChannelConfig.from_dict("C1", {"code_first": True}).extra == {}

    def test_organization_role_keys_pass_to_the_plugin_via_extra(self) -> None:
        """Organization keys (advisor/broadcast/shadow_source) are kept in `extra` for
        plugins to read, with no loss or change of the value.
        """
        org = {
            "advisor": "opus",
            "broadcast": "C999",
            "shadow_source": "C888",
        }
        config = ChannelConfig.from_dict("C1", dict(org))
        for key in org:
            assert key not in KNOWN_KEYS
        assert config.extra == org

    def test_mention_only_remains_only_in_extra_not_as_a_separate_key(self) -> None:
        """`mention_only` is not a replacement key: it stays in extra and does not change response judgment.

        answer_unaddressed defaults on (thread replies answer without a mention),
        so a mention-only channel sets answer_unaddressed: false. Top-level
        unmentioned posts answer by default too (answer_top_level defaults on).
        """
        default = ChannelConfig.from_dict("C1", {})
        assert default.answer_unaddressed is True
        assert default.answer_top_level is True
        explicit = ChannelConfig.from_dict("C1", {"mention_only": True})
        assert explicit.answer_unaddressed is True
        assert explicit.answer_top_level is True
        assert explicit.extra == {"mention_only": True}
        disabled_channel = ChannelConfig.from_dict("C1", {"answer_unaddressed": False})
        assert disabled_channel.answer_unaddressed is False


class TestFlatReplyDefault:
    def test_flat_reply_defaults_on(self) -> None:
        assert ChannelConfig.from_dict("C1", {}).flat_reply is True
        assert ChannelConfig(channel_id="C1").flat_reply is True
        assert ChannelConfig.from_dict("C1", {"flat_reply": False}).flat_reply is False

    def test_flat_only_for_top_level_trigger(self) -> None:
        on = ChannelConfig.from_dict("C1", {})
        assert reply_is_flat(on, "1.0", "1.0") is True
        assert reply_is_flat(on, "1.1", "1.0") is False
        assert reply_is_flat(on, "", "1.0") is True
        off = ChannelConfig.from_dict("C1", {"flat_reply": False})
        assert reply_is_flat(off, "1.0", "1.0") is False
        assert reply_is_flat(None, "1.0", "1.0") is False
