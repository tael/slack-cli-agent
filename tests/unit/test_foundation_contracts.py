
from __future__ import annotations

import sqlite3

from slack_cli_agent.config.channel import KNOWN_KEYS, ChannelConfig
from slack_cli_agent.session.ports import SessionKey, SessionRecord
from slack_cli_agent.session.store import SqliteSessionStore
from slack_cli_agent.storage.schema import MIGRATIONS, SCHEMA_VERSION


class Test신뢰등급정의는하나다:
    """TrustLevel is defined once; with two definitions, fixing only one silently breaks ordinal comparison."""

    def test_엔진이쓰는것과권한계층이쓰는것이같은객체다(self) -> None:
        from slack_cli_agent.auth.principal import TrustLevel as 권한계층
        from slack_cli_agent.engine.base import TrustLevel as 엔진  # type: ignore[attr-defined]

        assert 엔진 is 권한계층

    def test_엔진모듈에별도정의가없다(self) -> None:
        from slack_cli_agent.engine import base

        assert "class TrustLevel" not in __import__("inspect").getsource(base)


class Test세션의실행환경이영속된다:
    """The execution environment is set per conversation and never narrowed once
    widened, so per-conversation columns are needed.
    """

    def test_마이그레이션단계로들어간다(self) -> None:
        """Do not pin the version number here: the test would break at every new step for
        reasons unrelated to these columns. Pin the latest version in the one test that
        covers the newest step.
        """
        assert 2 in [단계[0] for 단계 in MIGRATIONS]
        assert SCHEMA_VERSION >= 2

    def test_sessions테이블에실행환경컬럼이있다(self, database) -> None:
        컬럼 = {행[1] for 행 in database.connect().execute("PRAGMA table_info(sessions)")}
        assert {"workdir", "model"} <= 컬럼

    def test_v1로만든DB도최신으로올라간다(self, tmp_path) -> None:
        경로 = tmp_path / "v1.db"
        연결 = sqlite3.connect(경로)
        for 문장 in MIGRATIONS[0][2]:
            연결.execute(문장)
        연결.execute("PRAGMA user_version = 1")
        연결.commit()
        연결.close()

        from slack_cli_agent.storage.database import Database

        db = Database(경로)
        db.migrate()
        컬럼 = {행[1] for 행 in db.connect().execute("PRAGMA table_info(sessions)")}
        assert {"workdir", "model"} <= 컬럼
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_실행환경이저장되고그대로돌아온다(self, database) -> None:
        저장소 = SqliteSessionStore(database)
        키 = SessionKey(scope="thread", key="C1:111.1")
        저장소.put(
            SessionRecord(
                scope=키.scope,
                key=키.key,
                session_id="s-1",
                engine="claude",
                created_at=100.0,
                last_seen_ts="111.1",
                updated_at=100.0,
                workdir="/tmp/work",
                model="opus",
            )
        )
        기록 = 저장소.get(키)
        assert 기록 is not None
        assert 기록.workdir == "/tmp/work"
        assert 기록.model == "opus"

    def test_실행환경없이저장하면빈값으로돌아온다(self, database) -> None:
        저장소 = SqliteSessionStore(database)
        키 = SessionKey(scope="thread", key="C1:222.2")
        저장소.put(
            SessionRecord(
                scope=키.scope,
                key=키.key,
                session_id="s-2",
                engine="claude",
                created_at=100.0,
                last_seen_ts="222.2",
                updated_at=100.0,
            )
        )
        기록 = 저장소.get(키)
        assert 기록 is not None
        assert 기록.workdir == ""
        assert 기록.model == ""


class Test채널설정키가정식필드다:
    """Channel keys in real use are first-class fields; string-key lookups let typos escape type checking."""

    def test_원본이쓰는키가필드로읽힌다(self) -> None:
        설정 = ChannelConfig.from_dict(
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
        assert 설정.session_scope == "channel"
        assert 설정.disclose_mechanism is True
        assert 설정.skills is True
        assert 설정.light_context is True
        assert 설정.rich is True
        assert 설정.chat == "quiet"

    def test_기본값은원본과같다(self) -> None:
        """rich and progress default on: markdown blocks are standard and rejection falls back to plain text."""
        설정 = ChannelConfig.from_dict("C1", {})
        assert 설정.session_scope == "thread"
        assert 설정.disclose_mechanism is False
        assert 설정.skills is False
        assert 설정.light_context is False
        assert 설정.rich is True
        assert 설정.progress is True
        assert 설정.chat == "normal"

    def test_정식필드는extra에서빠진다(self) -> None:
        설정 = ChannelConfig.from_dict("C1", {"rich": True, "chat": "active"})
        assert 설정.extra == {}

    def test_조직고유키는extra에남는다(self) -> None:
        """org_admins is company-specific and read by a plugin; it is not a core field."""
        설정 = ChannelConfig.from_dict("C1", {"org_admins": ["U1"]})
        assert 설정.extra == {"org_admins": ["U1"]}

    def test_operator_full키도필드로읽힌다(self) -> None:
        """Off by default, so a normal channel granting Bash by name is blocked at the settings stage."""
        assert "operator_full" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"operator_full": True}).operator_full is True
        assert ChannelConfig.from_dict("C1", {}).operator_full is False
        assert ChannelConfig.from_dict("C1", {"operator_full": True}).extra == {}

    def test_진행표시키도필드로읽힌다(self) -> None:
        """Progress display on/off is a proper field, not extra. Regression: looking up
        disclose_mechanism through extra always judged it off.
        """
        assert "progress" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"progress": True}).progress is True
        assert ChannelConfig.from_dict("C1", {"progress": False}).progress is False
        assert ChannelConfig.from_dict("C1", {"progress": True}).extra == {}

    def test_code_first키도필드로읽힌다(self) -> None:
        """Off by default; only enabled channels are subject to the finish review's
        code_first judgment. A proper field, so preflight catches typos and the value is
        never wrongly judged off.
        """
        assert "code_first" in KNOWN_KEYS
        assert ChannelConfig.from_dict("C1", {"code_first": True}).code_first is True
        assert ChannelConfig.from_dict("C1", {}).code_first is False
        assert ChannelConfig.from_dict("C1", {"code_first": True}).extra == {}

    def test_조직역할키는extra로플러그인에넘어간다(self) -> None:
        """Organization keys (advisor/broadcast/shadow_source) are kept in `extra` for
        plugins to read, with no loss or change of the value.
        """
        org = {
            "advisor": "opus",
            "broadcast": "C999",
            "shadow_source": "C888",
        }
        설정 = ChannelConfig.from_dict("C1", dict(org))
        for 키 in org:
            assert 키 not in KNOWN_KEYS
        assert 설정.extra == org

    def test_mention_only는별도키가아니라extra에만남는다(self) -> None:
        """`mention_only` is not a replacement key: it stays in extra and does not change response judgment.

        answer_unaddressed defaults on (thread replies answer without a mention),
        so a mention-only channel sets answer_unaddressed: false. Top-level
        unmentioned posts stay closed.
        """
        기본 = ChannelConfig.from_dict("C1", {})
        assert 기본.answer_unaddressed is True
        assert 기본.answer_top_level is False
        명시 = ChannelConfig.from_dict("C1", {"mention_only": True})
        assert 명시.answer_unaddressed is True
        assert 명시.answer_top_level is False
        assert 명시.extra == {"mention_only": True}
        끈채널 = ChannelConfig.from_dict("C1", {"answer_unaddressed": False})
        assert 끈채널.answer_unaddressed is False
