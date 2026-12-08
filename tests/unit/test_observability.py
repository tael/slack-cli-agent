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
    def test_one_item_accumulates_in_db(self, audit_log) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long")
        rows = log._fetch_all("SELECT * FROM audit")
        assert len(rows) == 1
        assert rows[0]["kind"] == "split"
        assert rows[0]["channel"] == "C1"
        assert rows[0]["thread_ts"] == "T1"

    def test_payload_carries_extra_fields_as_is(self, audit_log) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long", parts=3)
        row = log._fetch_all("SELECT * FROM audit")[0]
        payload = json.loads(row["payload"])
        assert payload["reason"] == "too_long"
        assert payload["parts"] == 3

    def test_one_line_also_remains_in_the_jsonl_file(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1", reason="too_long")
        lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["kind"] == "split"
        assert entry["channel"] == "C1"
        assert entry["reason"] == "too_long"

    def test_multiple_items_accumulate(self, audit_log, jsonl_path) -> None:
        log, _clock = audit_log
        log.record("split", channel="C1", thread_ts="T1")
        log.record("post_failed", channel="C1", thread_ts="T1")
        assert len(log._fetch_all("SELECT * FROM audit")) == 2
        assert len(jsonl_path.read_text(encoding="utf-8").splitlines()) == 2

    def test_record_time_is_stamped_as_now(self, audit_log) -> None:
        log, clock = audit_log
        log.record("split", channel="C1", thread_ts="T1")
        row = log._fetch_all("SELECT * FROM audit")[0]
        assert row["at"] == clock["now"]


class TestAuditLogRecordRequest:
    def test_request_handling_record_carries_all_required_fields(self, audit_log, jsonl_path) -> None:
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

    def test_includes_user_and_turn_count(self, audit_log, jsonl_path) -> None:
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

    def test_no_turn_count_given_stores_none_as_unknown(self, audit_log) -> None:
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
    def test_new_incident_category_equals_string_literal(self) -> None:
        assert IncidentKind.LATE_ADDENDUM.value == "late_addendum"
        assert IncidentKind.WRONG_ADDRESSEE.value == "wrong_addressee"
        assert IncidentKind.REWRITE_LOSS.value == "rewrite_loss"
        assert IncidentKind.SILENT.value == "silent"

    def test_can_be_used_in_record_as_is(self, audit_log) -> None:
        log, _clock = audit_log
        log.record(IncidentKind.LATE_ADDENDUM, channel="C1", thread_ts="T1", ok=True)
        row = log._fetch_all("SELECT * FROM audit")[0]
        assert row["kind"] == "late_addendum"

    def test_blank_kind_is_treated_as_request(self) -> None:
        assert normalize_kind(None) == "request"
        assert normalize_kind("") == "request"
        assert normalize_kind("late_addendum") == "late_addendum"


class TestNoticeCatalog:
    @pytest.fixture
    def catalog(self) -> NoticeCatalog:
        return NoticeCatalog()

    def test_general_answer_that_is_not_guidance_text_is_false(self, catalog: NoticeCatalog) -> None:
        assert catalog.is_notice("이건 실제 답변입니다.") is False

    def test_empty_string_is_not_guidance_text(self, catalog: NoticeCatalog) -> None:
        assert catalog.is_notice("") is False
        assert catalog.is_notice(None) is False

    def test_all_default_guidance_texts_are_recognized(self, catalog: NoticeCatalog) -> None:
        for key_ in NoticeKey:
            text = catalog.render(key_)
            assert catalog.is_notice(text) is True

    def test_recognized_even_with_surrounding_whitespace(self, catalog: NoticeCatalog) -> None:
        text = catalog.render(NoticeKey.BUSY)
        assert catalog.is_notice(f"  {text}  ") is True

    def test_render_returns_the_registered_phrase_as_is(self, catalog: NoticeCatalog) -> None:
        assert catalog.render(NoticeKey.JOINED) == "이 채널에 등록했습니다. 이제 여기서 답합니다."

    def test_can_be_overridden_with_custom_phrase(self) -> None:
        catalog = NoticeCatalog(overrides={NoticeKey.BUSY: "다른 문구"})
        assert catalog.render(NoticeKey.BUSY) == "다른 문구"
        assert catalog.is_notice("다른 문구") is True
        assert catalog.is_notice("앞 요청을 처리 중입니다. 끝나면 이어서 답하겠습니다.") is False

    def test_rendering_an_unknown_key_raises(self, catalog: NoticeCatalog) -> None:
        with pytest.raises(KeyError):
            catalog.render("존재하지않는키")


class TestAuditRecordSerialization:
    """One unserializable field must not drop the whole request record or fail the caller."""

    def _audit(self, database, tmp_path):
        from slack_cli_agent.observability.audit import AuditLog
        return AuditLog(database, tmp_path / "audit.jsonl"), tmp_path / "audit.jsonl"

    def test_usage_made_by_engine_is_recorded_as_is(self, database, tmp_path) -> None:
        from slack_cli_agent.engine.base import Usage
        audit, path = self._audit(database, tmp_path)
        usage = Usage.from_native({"input_tokens": 7}, {"input_tokens": "input_tokens"})
        audit.record_request(
            channel="C1", thread_ts="1.1", message_ts="1.1", session_id="s",
            resumed=False, model="m", effort="low", elapsed=1.0, ok=True,
            usage=usage.as_audit_dict(),
        )
        record = json.loads(path.read_text(encoding="utf-8").strip())
        assert record["usage"]["input_tokens"] == 7
        assert "output_tokens" in record["usage"]["unavailable"]

    def test_record_remains_even_when_a_value_not_writable_as_json_arrives(self, database, tmp_path) -> None:
        audit, path = self._audit(database, tmp_path)
        audit.record("request", channel="C1", odd_value=frozenset({"b", "a"}))
        record = json.loads(path.read_text(encoding="utf-8").strip())
        assert record["odd_value"] == ["a", "b"]

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            # sorted() raises TypeError on these.
            ("비교_불가_집합", {1, "x"}),
            # json's default hook is never called for non-string keys.
            ("튜플_키_사전", {(1, 2): "값"}),
            ("객체", object()),
        ],
    )
    def test_request_record_remains_whatever_type_arrives(self, database, tmp_path, name, value) -> None:
        audit, path = self._audit(database, tmp_path)
        audit.record("request", channel="C1", odd_value=value, sound_value=7)
        record = json.loads(path.read_text(encoding="utf-8").strip())
        assert record["sound_value"] == 7
        assert record["channel"] == "C1"

    def test_record_remains_even_with_circular_reference(self, database, tmp_path) -> None:
        audit, path = self._audit(database, tmp_path)
        hook_ring: dict = {"이름": "고리"}
        hook_ring["자신"] = hook_ring
        audit.record("request", channel="C1", odd_value=hook_ring, sound_value=7)
        record = json.loads(path.read_text(encoding="utf-8").strip())
        assert record["sound_value"] == 7
        # A depth limit alone raises nothing but leaves 20 nested levels in the record.
        assert record["odd_value"] == {"이름": "고리", "자신": "<순환 참조>"}


class TestEnumsStoredAsTheirValues:
    """Dropping StrEnum makes str() yield 'IncidentKind.REQUEST' in logs and f-strings."""

    enumeration: ClassVar[tuple[type[StrEnum], ...]] = (
        IncidentKind, JobStatus, NoticeKey, ConnectionKind, SessionScope,
    )

    @pytest.mark.parametrize("enum_cls", enumeration)
    def test_is_strenum(self, enum_cls: type[StrEnum]) -> None:
        assert issubclass(enum_cls, StrEnum), enum_cls.__name__

    @pytest.mark.parametrize("enum_cls", enumeration)
    def test_str_and_json_equal_the_value(self, enum_cls: type[StrEnum]) -> None:
        for member in enum_cls:
            assert str(member) == member.value
            assert json.dumps(member) == json.dumps(member.value)

    @pytest.mark.parametrize("enum_cls", enumeration)
    def test_also_enters_sqlite_as_a_value(self, enum_cls: type[StrEnum]) -> None:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE t(v TEXT)")
        for member in enum_cls:
            con.execute("INSERT INTO t VALUES (?)", (member,))
        stored = [row[0] for row in con.execute("SELECT v FROM t")]
        assert stored == [m.value for m in enum_cls]


class TestAuditPortContract:
    """EngineRunner treats a normal record() return as proof the record landed; never swallow failures."""

    def test_unwritable_jsonl_raises_exception(self, database, tmp_path) -> None:
        from slack_cli_agent.observability.audit import AuditLog

        # A directory where the file belongs makes append fail.
        path = tmp_path / "audit.jsonl"
        path.mkdir()
        with pytest.raises(OSError):
            AuditLog(database, path).record("capability", engine="fake")

    def test_raises_exception_when_db_unwritable(self, tmp_path) -> None:
        from slack_cli_agent.observability.audit import AuditLog
        from slack_cli_agent.storage.database import Database

        db = Database(tmp_path / "없는디렉터리" / "a.db")
        with pytest.raises(sqlite3.Error):
            AuditLog(db, tmp_path / "audit.jsonl").record("capability", engine="fake")


class TestNoticeKeyOrphan:
    """A mode notice with no command emitting it makes is_notice() match text nobody sends."""

    def test_mode_guidance_texts_all_issued_by_admin_command(self) -> None:
        from pathlib import Path

        import slack_cli_agent

        admin = Path(slack_cli_agent.__file__).parent / "admin"
        body = "\n".join(path.read_text(encoding="utf-8") for path in admin.rglob("*.py"))
        mode_key = [key.name for key in NoticeKey if key.name.startswith("MODE_")]
        unused = [name for name in mode_key if f"NoticeKey.{name}" not in body]
        assert unused == []
