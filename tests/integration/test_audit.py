"""Real temporary SQLite and JSONL sinks, including write failures and restart."""

import json
import sqlite3
from datetime import datetime

import pytest
from pydantic import ValidationError

from news_assistant.telemetry.audit import AuditError, AuditEvent, AuditJournal
from news_assistant.telemetry.redaction import Redactor


def event(name="request.started", **kwargs):
    return AuditEvent(event=name, session_id="s1", run_id="r1", operation_id="op1", **kwargs)


def journal(tmp_path, **kwargs):
    return AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "agent.jsonl", **kwargs)


def read_log(tmp_path):
    return [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def test_correlated_start_finish_and_retry_are_persisted_once(tmp_path):
    start = event(trace_id="trace1", details={"query_redacted": "Новости AI"})
    with journal(tmp_path) as audit:
        audit.record(start)
        audit.record(start)
        audit.record(event("request.finished", status="success", duration_ms=23))
        rows = audit.db.execute("SELECT body_json FROM audit_events ORDER BY sequence").fetchall()
        assert [json.loads(row[0]) for row in rows] == read_log(tmp_path)
        assert audit.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert audit.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert len(read_log(tmp_path)) == 2
    assert read_log(tmp_path)[0]["trace_id"] == "trace1"


def test_both_sinks_are_redacted(tmp_path):
    secret = "test-credential-value"
    with journal(tmp_path, redactor=Redactor((secret,))) as audit:
        audit.record(
            event(
                details={
                    "api_key": secret,
                    "args_redacted": {"nested": f"text {secret}", "token": "other-secret"},
                    "query_redacted": "Authorization: Bearer hidden-token",
                    "source": "https://user:pass@example.org/path?signature=signed-secret#fragment",
                    "headers": {"anything": "private-header"},
                    "audio": "private-audio",
                }
            )
        )
        stored = audit.db.execute("SELECT body_json FROM audit_events").fetchone()[0]
    combined = stored + (tmp_path / "agent.jsonl").read_text(encoding="utf-8")
    for forbidden in (
        secret,
        "other-secret",
        "hidden-token",
        "signed-secret",
        "user:pass",
        "private-header",
        "private-audio",
    ):
        assert forbidden not in combined
    assert "https://example.org/path" in combined


def test_failure_of_jsonl_preserves_pending_event_and_can_be_replayed(tmp_path, monkeypatch):
    start = event()
    with journal(tmp_path) as audit:

        def broken_append(body):
            raise OSError("sensitive OS details must not be exposed")

        with monkeypatch.context() as patch:
            patch.setattr(audit, "_append_jsonl", broken_append)
            with pytest.raises(AuditError, match="Cannot write diagnostic"):
                audit.record(start)
        assert audit.db.execute("SELECT jsonl_pending FROM audit_events").fetchone()[0] == 1
        audit.record(start)
        assert audit.db.execute("SELECT jsonl_pending FROM audit_events").fetchone()[0] == 0
    assert len(read_log(tmp_path)) == 1


def test_failed_start_prevents_following_operation(tmp_path, monkeypatch):
    executed = []
    with journal(tmp_path) as audit:
        monkeypatch.setattr(audit, "_append_jsonl", lambda body: (_ for _ in ()).throw(OSError()))
        with pytest.raises(AuditError):
            audit.record(event())
            executed.append("external operation")
    assert not executed


def test_sqlite_failure_does_not_write_jsonl(tmp_path):
    with journal(tmp_path) as audit:
        audit.db.execute("PRAGMA query_only = ON")
        with pytest.raises(AuditError, match="Cannot persist"):
            audit.record(event())
    assert not (tmp_path / "agent.jsonl").exists()


def test_restart_recovers_all_unfinished_operation_kinds(tmp_path):
    with journal(tmp_path) as audit:
        for number, name in enumerate(("request.started", "llm.started", "tool.requested")):
            audit.record(
                AuditEvent(event=name, session_id="s1", run_id="r1", operation_id=f"op{number}")
            )
    with journal(tmp_path) as audit:
        assert audit.recover_interrupted() == 3
        assert audit.recover_interrupted() == 0
    finished = [row for row in read_log(tmp_path) if row["event"].endswith(".finished")]
    assert len(finished) == 3
    assert all(row["status"] == "interrupted" and row["duration_ms"] >= 0 for row in finished)


@pytest.mark.parametrize("status", ["success", "partial", "error", "rejected", "cancelled"])
def test_finished_operations_are_not_recovered(tmp_path, status):
    with journal(tmp_path) as audit:
        audit.record(event())
        audit.record(event("request.finished", status=status, duration_ms=1))
        assert audit.recover_interrupted() == 0


def test_invalid_transitions_do_not_append(tmp_path):
    with journal(tmp_path) as audit:
        with pytest.raises(AuditError, match="Invalid operation finish"):
            audit.record(event("request.finished", status="error", duration_ms=1))
        audit.record(event())
        with pytest.raises(AuditError, match="already started"):
            audit.record(event())
        with pytest.raises(AuditError, match="Invalid operation finish"):
            audit.record(event("tool.finished", status="error", duration_ms=1))
    assert len(read_log(tmp_path)) == 1


def test_reused_event_id_with_new_content_is_rejected(tmp_path):
    start = event()
    with journal(tmp_path) as audit:
        audit.record(start)
        with pytest.raises(AuditError, match="reused"):
            audit.record(start.model_copy(update={"details": {"different": True}}))


def test_rotation_keeps_bounded_backups_with_valid_json(tmp_path):
    with journal(tmp_path, max_bytes=600, backup_count=2) as audit:
        for number in range(6):
            audit.record(
                AuditEvent(
                    event="tool.requested", session_id="s1", run_id="r1", operation_id=f"op{number}"
                )
            )
        assert audit.db.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 6
    paths = list(tmp_path.glob("agent.jsonl*"))
    assert len(paths) == 3
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            assert json.loads(line)["event"] == "tool.requested"


def test_unsupported_schema_version_is_not_overwritten(tmp_path):
    path = tmp_path / "audit.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 999")
    with pytest.raises(AuditError):
        journal(tmp_path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 999


def test_bad_database_path_is_safe_error(tmp_path):
    with pytest.raises(AuditError, match="Cannot initialize"):
        AuditJournal(tmp_path, tmp_path / "agent.jsonl")


def test_closed_journal_refuses_writes(tmp_path):
    audit = journal(tmp_path)
    audit.close()
    with pytest.raises(AuditError, match="closed"):
        audit.record(event())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "success"},
        {"duration_ms": 1},
        {"timestamp": datetime(2026, 1, 1)},
    ],
)
def test_bad_start_event_is_rejected(kwargs):
    with pytest.raises(ValidationError):
        event(**kwargs)


def test_finish_requires_duration_and_status():
    with pytest.raises(ValidationError):
        event("request.finished")


def test_redaction_is_bounded_and_does_not_mutate_input():
    data = {"password": "secret", "safe": ["sk-test-key", "x" * 3000]}
    cleaned = Redactor().clean(data)
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["safe"][0] == "[REDACTED]"
    assert len(cleaned["safe"][1]) == 2000
    assert data["password"] == "secret"


def test_finish_cannot_switch_session(tmp_path):
    with journal(tmp_path) as audit:
        audit.record(event())
        finish = event("request.finished", status="success", duration_ms=1)
        with pytest.raises(AuditError, match="session mismatch"):
            audit.record(finish.model_copy(update={"session_id": "different-session"}))


def test_reopen_replays_pending_event_and_repairs_partial_line(tmp_path, monkeypatch):
    start = event()
    with journal(tmp_path) as audit:

        def partial_write(body):
            (tmp_path / "agent.jsonl").write_bytes(body.encode()[:40])
            raise OSError("Simulated interrupted write")

        monkeypatch.setattr(audit, "_append_jsonl", partial_write)
        with pytest.raises(AuditError):
            audit.record(start)
    with journal(tmp_path) as audit:
        assert audit.db.execute("SELECT jsonl_pending FROM audit_events").fetchone()[0] == 0
    assert [row["event_id"] for row in read_log(tmp_path)] == [start.event_id]


def test_partial_line_repair_preserves_complete_lines(tmp_path, monkeypatch):
    with journal(tmp_path) as audit:
        start = event()
        audit.record(start)
        finish = event("request.finished", status="success", duration_ms=1)

        def partial_write(body):
            with (tmp_path / "agent.jsonl").open("ab") as stream:
                stream.write(b'{"partial":')
            raise OSError()

        with monkeypatch.context() as patch:
            patch.setattr(audit, "_append_jsonl", partial_write)
            with pytest.raises(AuditError):
                audit.record(finish)
        audit.flush_pending()
    assert [row["event_id"] for row in read_log(tmp_path)] == [start.event_id, finish.event_id]
