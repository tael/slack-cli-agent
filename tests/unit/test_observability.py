"""Audit log and notice catalog."""

from __future__ import annotations

import json
import sqlite3
from enum import StrEnum
from typing import ClassVar

import pytest

from slack_cli_agent.jobs.ports import JobStatus
from slack_cli_agent.observability.audit import AuditLog, IncidentKind, normalize_kind
from slack_cli_agent.observability.notices import NoticeCatalog, NoticeKey
from slack_cli_agent.reliability.connection import ConnectionKind
from slack_cli_agent.session.ports import SessionScope


@pytest.fixture
def jsonl_path(tmp_path):
    return tmp_path / "audit.jsonl"


@pytest.fixture
def audit_log(database, jsonl_path) -> tuple[AuditLog, dict[str, float]]:
    clock = {"now": 1_700_000_000.0}
    return AuditLog(database, jsonl_path, now=lambda: clock["now"]), clock


class TestAuditLogRecord:
    def test_DB에_한_건이_쌓인다(self, audit_log) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long")
        rows = log._fetch_all("SELECT * FROM audit")
        assert len(rows) == 1
        assert rows[0]["kind"] == "split"
        assert rows[0]["channel"] == "C1"
        assert rows[0]["thread_ts"] == "T1"

    def test_payload에_추가필드가_그대로_담긴다(self, audit_log) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long", parts=3)
        row = log._fetch_all("SELECT * FROM audit")[0]
        payload = json.loads(row["payload"])
        assert payload["reason"] == "too_long"
        assert payload["parts"] == 3

    def test_jsonl_파일에도_한_줄이_남는다(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long")
        lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["kind"] == "split"
        assert entry["channel"] == "C1"
        assert entry["reason"] == "too_long"

    def test_여러_건이_누적된다(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1")
        log.record("post_failed", channel="C1", thread_ts="T1")
        assert len(log._fetch_all("SELECT * FROM audit")) == 2
        assert len(jsonl_path.read_text(encoding="utf-8").splitlines()) == 2

    def test_기록_시각이_now로_찍힌다(self, audit_log) -> None:
        log, clock = audit_log
        log.record("split", channel="C1", thread_ts="T1")
        row = log._fetch_all("SELECT * FROM audit")[0]
        assert row["at"] == clock["now"]


class TestAuditLogRecordRequest:
    def test_요청_처리_기록에_필요_필드가_모두_담긴다(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record_request(
            channel="C1", thread_ts="T1", message_ts="T1",
            session_id="sid-1", resumed=True, model="claude-x", effort="high",
            first_reaction_sec=1.2, queue_wait_sec=0.4, elapsed=12.3,
            usage={"input_tokens": 100, "output_tokens": 50}, ok=True,
        )
        row = log._fetch_all("SELECT * FROM audit")[0]
        assert row["kind"] == "request"
        payload = json.loads(row["payload"])
        for field in (
            "message_ts", "session_id", "resumed", "model", "effort",
            "first_reaction_sec", "queue_wait_sec", "elapsed", "usage", "ok",
        ):
            assert field in payload

        entry = json.loads(jsonl_path.read_text(encoding="utf-8").splitlines()[0])
        assert entry["model"] == "claude-x"
        assert entry["ok"] is True

    def test_사용자와_턴_수가_담긴다(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record_request(
            channel="C1", thread_ts="T1", message_ts="T1",
            session_id="sid-1", resumed=True, model="claude-x", effort="high",
            elapsed=12.3, ok=True, user="U1", turns=3,
        )
        row = log._fetch_all("SELECT * FROM audit")[0]
        payload = json.loads(row["payload"])
        assert payload["user"] == "U1"
        assert payload["turns"] == 3

        entry = json.loads(jsonl_path.read_text(encoding="utf-8").splitlines()[0])
        assert entry["user"] == "U1"
        assert entry["turns"] == 3

    def test_턴_수를_안_주면_모름으로_None이_담긴다(self, audit_log) -> None:
        """Zero turns and unknown must stay distinct — codex never reports a turn count."""
        log, _clock = audit_log
        log.record_request(
            channel="C1", thread_ts="T1", message_ts="T1",
            session_id="sid-1", resumed=False, model="codex-x", effort="high",
            elapsed=1.0, ok=True,
        )
        payload = json.loads(log._fetch_all("SELECT * FROM audit")[0]["payload"])
        assert payload["turns"] is None
        assert payload["user"] == ""


class TestIncidentKind:
    def test_새_사건_종류가_문자열_리터럴과_같다(self) -> None:
        assert IncidentKind.LATE_ADDENDUM.value == "late_addendum"
        assert IncidentKind.WRONG_ADDRESSEE.value == "wrong_addressee"
        assert IncidentKind.REWRITE_LOSS.value == "rewrite_loss"
        assert IncidentKind.SILENT.value == "silent"

    def test_기록에_그대로_쓸_수_있다(self, audit_log) -> None:
        log, _clock = audit_log
        log.record(IncidentKind.LATE_ADDENDUM, channel="C1", thread_ts="T1", ok=True)
        row = log._fetch_all("SELECT * FROM audit")[0]
        assert row["kind"] == "late_addendum"

    def test_kind이_비어있으면_request로_본다(self) -> None:
        assert normalize_kind(None) == "request"
        assert normalize_kind("") == "request"
        assert normalize_kind("late_addendum") == "late_addendum"


class TestNoticeCatalog:
    @pytest.fixture
    def catalog(self) -> NoticeCatalog:
        return NoticeCatalog()

    def test_안내문이_아닌_일반_답변은_False(self, catalog: NoticeCatalog) -> None:
        assert catalog.is_notice("이건 실제 답변입니다.") is False

    def test_빈_문자열은_안내문이_아니다(self, catalog: NoticeCatalog) -> None:
        assert catalog.is_notice("") is False
        assert catalog.is_notice(None) is False

    def test_기본_안내문_전부가_인식된다(self, catalog: NoticeCatalog) -> None:
        for key_ in NoticeKey:
            text = catalog.render(key_)
            assert catalog.is_notice(text) is True

    def test_앞뒤_공백이_있어도_인식된다(self, catalog: NoticeCatalog) -> None:
        text = catalog.render(NoticeKey.BUSY)
        assert catalog.is_notice(f"  {text}  ") is True

    def test_render는_등록된_문구를_그대로_돌려준다(self, catalog: NoticeCatalog) -> None:
        assert catalog.render(NoticeKey.JOINED) == "이 채널에 등록했습니다. 이제 여기서 답합니다."

    def test_커스텀_문구로_덮어쓸_수_있다(self) -> None:
        catalog = NoticeCatalog(overrides={NoticeKey.BUSY: "다른 문구"})
        assert catalog.render(NoticeKey.BUSY) == "다른 문구"
        assert catalog.is_notice("다른 문구") is True
        assert catalog.is_notice("앞 요청을 처리 중입니다. 끝나면 이어서 답하겠습니다.") is False

    def test_모르는_키를_render하면_예외(self, catalog: NoticeCatalog) -> None:
        with pytest.raises(KeyError):
            catalog.render("존재하지않는키")


class TestAudit기록직렬화:
    """One unserializable field must not drop the whole request record or fail the caller."""

    def _감사(self, database, tmp_path):
        from slack_cli_agent.observability.audit import AuditLog
        return AuditLog(database, tmp_path / "audit.jsonl"), tmp_path / "audit.jsonl"

    def test_엔진이_만든_usage가_그대로_기록된다(self, database, tmp_path) -> None:
        from slack_cli_agent.engine.base import Usage
        감사, 경로 = self._감사(database, tmp_path)
        usage = Usage.from_native({"input_tokens": 7}, {"input_tokens": "input_tokens"})
        감사.record_request(
            channel="C1", thread_ts="1.1", message_ts="1.1", session_id="s",
            resumed=False, model="m", effort="low", elapsed=1.0, ok=True,
            usage=usage.as_audit_dict(),
        )
        기록 = json.loads(경로.read_text(encoding="utf-8").strip())
        assert 기록["usage"]["input_tokens"] == 7
        assert "output_tokens" in 기록["usage"]["unavailable"]

    def test_json으로_못_쓰는_값이_와도_기록이_남는다(self, database, tmp_path) -> None:
        감사, 경로 = self._감사(database, tmp_path)
        감사.record("request", channel="C1", 이상한값=frozenset({"b", "a"}))
        기록 = json.loads(경로.read_text(encoding="utf-8").strip())
        assert 기록["이상한값"] == ["a", "b"]

    @pytest.mark.parametrize(
        ("이름", "값"),
        [
            # sorted() raises TypeError on these.
            ("비교_불가_집합", {1, "x"}),
            # json's default hook is never called for non-string keys.
            ("튜플_키_사전", {(1, 2): "값"}),
            ("객체", object()),
        ],
    )
    def test_어떤_타입이_와도_그_요청_기록은_남는다(self, database, tmp_path, 이름, 값) -> None:
        감사, 경로 = self._감사(database, tmp_path)
        감사.record("request", channel="C1", 이상한값=값, 멀쩡한값=7)
        기록 = json.loads(경로.read_text(encoding="utf-8").strip())
        assert 기록["멀쩡한값"] == 7
        assert 기록["channel"] == "C1"

    def test_순환_참조가_있어도_기록이_남는다(self, database, tmp_path) -> None:
        감사, 경로 = self._감사(database, tmp_path)
        고리: dict = {"이름": "고리"}
        고리["자신"] = 고리
        감사.record("request", channel="C1", 이상한값=고리, 멀쩡한값=7)
        기록 = json.loads(경로.read_text(encoding="utf-8").strip())
        assert 기록["멀쩡한값"] == 7
        # A depth limit alone raises nothing but leaves 20 nested levels in the record.
        assert 기록["이상한값"] == {"이름": "고리", "자신": "<순환 참조>"}


class Test열거형은_값_그대로_저장된다:
    """Dropping StrEnum makes str() yield 'IncidentKind.REQUEST' in logs and f-strings."""

    열거형: ClassVar[tuple[type[StrEnum], ...]] = (
        IncidentKind, JobStatus, NoticeKey, ConnectionKind, SessionScope,
    )

    @pytest.mark.parametrize("enum_cls", 열거형)
    def test_StrEnum_이다(self, enum_cls: type[StrEnum]) -> None:
        assert issubclass(enum_cls, StrEnum), enum_cls.__name__

    @pytest.mark.parametrize("enum_cls", 열거형)
    def test_str_과_json_이_값과_같다(self, enum_cls: type[StrEnum]) -> None:
        for member in enum_cls:
            assert str(member) == member.value
            assert json.dumps(member) == json.dumps(member.value)

    @pytest.mark.parametrize("enum_cls", 열거형)
    def test_sqlite_에도_값으로_들어간다(self, enum_cls: type[StrEnum]) -> None:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE t(v TEXT)")
        for member in enum_cls:
            con.execute("INSERT INTO t VALUES (?)", (member,))
        저장된 = [row[0] for row in con.execute("SELECT v FROM t")]
        assert 저장된 == [m.value for m in enum_cls]


class Test감사_포트_계약:
    """EngineRunner treats a normal record() return as proof the record landed; never swallow failures."""

    def test_jsonl_을_못_쓰면_예외를_낸다(self, database, tmp_path) -> None:
        from slack_cli_agent.observability.audit import AuditLog

        # A directory where the file belongs makes append fail.
        경로 = tmp_path / "audit.jsonl"
        경로.mkdir()
        with pytest.raises(OSError):
            AuditLog(database, 경로).record("capability", engine="fake")

    def test_db_를_못_쓰면_예외를_낸다(self, tmp_path) -> None:
        from slack_cli_agent.observability.audit import AuditLog
        from slack_cli_agent.storage.database import Database

        db = Database(tmp_path / "없는디렉터리" / "a.db")
        with pytest.raises(sqlite3.Error):
            AuditLog(db, tmp_path / "audit.jsonl").record("capability", engine="fake")


class TestNoticeKeyOrphan:
    """A mode notice with no command emitting it makes is_notice() match text nobody sends."""

    def test_MODE_안내문은_모두_admin_명령이_낸다(self) -> None:
        from pathlib import Path

        import slack_cli_agent

        admin = Path(slack_cli_agent.__file__).parent / "admin"
        본문 = "\n".join(경로.read_text(encoding="utf-8") for 경로 in admin.rglob("*.py"))
        모드키 = [키.name for 키 in NoticeKey if 키.name.startswith("MODE_")]
        미사용 = [이름 for 이름 in 모드키 if f"NoticeKey.{이름}" not in 본문]
        assert 미사용 == []


class TestLongTurnNotice:
    def test_is_notice_가_LONG_TURN_문구를_인식한다(self) -> None:
        catalog = NoticeCatalog()

        assert catalog.is_notice(catalog.render(NoticeKey.LONG_TURN))
        assert catalog.is_notice("  " + catalog.render(NoticeKey.LONG_TURN) + "\n")
