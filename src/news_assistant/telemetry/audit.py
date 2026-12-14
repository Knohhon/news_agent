"""Synchronous, thread-confined audit journal; run it in the future I/O worker.

SQLite is authoritative. JSONL delivery is at least once across crashes; event_id
allows consumers to deduplicate. A failed local sink raises before callers proceed.
"""

import json
import os
import sqlite3
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Literal, Protocol, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from news_assistant.telemetry.redaction import Redactor

EventName = Literal[
    "request.started",
    "request.finished",
    "llm.started",
    "llm.finished",
    "tool.requested",
    "tool.finished",
    "telemetry.export_error",
]
TerminalStatus = Literal["success", "partial", "error", "rejected", "cancelled", "interrupted"]
_STARTS = {
    "request.started": "request.finished",
    "llm.started": "llm.finished",
    "tool.requested": "tool.finished",
}


class AuditError(RuntimeError):
    """An audit sink failed; the associated external operation must not proceed."""


class AuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    event_id: str = Field(default_factory=lambda: uuid4().hex)
    schema_version: Literal[1] = 1
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    level: Literal["INFO", "ERROR"] = "INFO"
    event: EventName
    session_id: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    operation_id: str = Field(min_length=1, max_length=200)
    trace_id: str | None = None
    span_id: str | None = None
    status: TerminalStatus | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    details: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_lifecycle(self) -> Self:
        if self.timestamp.utcoffset() is None:
            raise ValueError("Audit timestamp requires a timezone.")
        if self.event in _STARTS:
            if self.status is not None or self.duration_ms is not None:
                raise ValueError("Start events cannot have terminal fields.")
        elif self.event == "telemetry.export_error":
            if self.status is not None or self.duration_ms is not None:
                raise ValueError("Diagnostic events cannot have terminal fields.")
        elif self.status is None or self.duration_ms is None:
            raise ValueError("Finished events need status and duration_ms.")
        return self


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None: ...


class AuditJournal:
    def __init__(
        self,
        db_path: Path,
        log_path: Path,
        *,
        redactor: Redactor | None = None,
        max_bytes: int = 10_485_760,
        backup_count: int = 5,
    ):
        if max_bytes < 1 or backup_count < 1:
            raise ValueError("Rotation limits must be positive.")
        self.log_path = log_path
        self.redactor = redactor or Redactor()
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._db: sqlite3.Connection | None = None
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(db_path, timeout=5)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA busy_timeout = 5000")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                migration = files("news_assistant.memory").joinpath("migrations/001_audit.sql")
                self._db.executescript(migration.read_text(encoding="utf-8"))
            elif version != 1:
                raise AuditError("Unsupported audit database version.")
            self.flush_pending()
        except (OSError, sqlite3.Error, AuditError):
            self.close()
            raise AuditError("Cannot initialize local audit.") from None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise AuditError("Audit journal is closed.")
        return self._db

    def record(self, event: AuditEvent) -> None:
        # Correlation identifiers are opaque app-generated IDs, never free text.
        body = event.model_dump(mode="json")
        body["timestamp"] = event.timestamp.astimezone(UTC).isoformat()
        body["details"] = self.redactor.clean(event.details)
        serialized = json.dumps(body, ensure_ascii=False, allow_nan=False)
        try:
            with self.db:
                existing = self.db.execute(
                    "SELECT body_json FROM audit_events WHERE event_id = ?",
                    (event.event_id,),
                ).fetchone()
                if existing is not None:
                    if existing[0] != serialized:
                        raise AuditError("Audit event ID reused with different content.")
                else:
                    self._check_transition(event)
                    self.db.execute(
                        "INSERT INTO audit_events "
                        "(event_id, run_id, operation_id, event, timestamp, body_json) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            event.event_id,
                            event.run_id,
                            event.operation_id,
                            event.event,
                            body["timestamp"],
                            serialized,
                        ),
                    )
            self.flush_pending()
        except (OSError, sqlite3.Error):
            raise AuditError("Cannot persist local audit.") from None

    def _check_transition(self, event: AuditEvent) -> None:
        if event.event == "telemetry.export_error":
            return
        previous = self.db.execute(
            "SELECT event, body_json FROM audit_events WHERE run_id = ? AND operation_id = ?",
            (event.run_id, event.operation_id),
        ).fetchall()
        if event.event in _STARTS:
            if previous:
                raise AuditError("Operation already started.")
        elif len(previous) != 1 or _STARTS.get(previous[0][0]) != event.event:
            raise AuditError("Invalid operation finish.")
        elif json.loads(previous[0]["body_json"])["session_id"] != event.session_id:
            raise AuditError("Operation session mismatch.")

    def flush_pending(self) -> None:
        try:
            rows = self.db.execute(
                "SELECT event_id, body_json FROM audit_events WHERE jsonl_pending = 1 "
                "ORDER BY sequence",
            ).fetchall()
            if rows:
                self._repair_partial_line()
            for row in rows:
                self._append_jsonl(row["body_json"])
                with self.db:
                    self.db.execute(
                        "UPDATE audit_events SET jsonl_pending = 0 WHERE event_id = ?",
                        (row["event_id"],),
                    )
        except (OSError, sqlite3.Error):
            raise AuditError("Cannot write diagnostic audit log.") from None

    def _repair_partial_line(self) -> None:
        """Remove only an incomplete trailing line before replaying pending events."""
        if not self.log_path.exists():
            return
        with self.log_path.open("r+b") as stream:
            end = stream.seek(0, os.SEEK_END)
            if not end:
                return
            stream.seek(end - 1)
            if stream.read(1) == b"\n":
                return
            position = end
            while position:
                start = max(0, position - 4096)
                stream.seek(start)
                chunk = stream.read(position - start)
                newline = chunk.rfind(b"\n")
                if newline >= 0:
                    stream.truncate(start + newline + 1)
                    break
                position = start
            else:
                stream.truncate(0)
            stream.flush()
            os.fsync(stream.fileno())

    def _append_jsonl(self, body: str) -> None:
        payload = (body + "\n").encode("utf-8")
        if self.log_path.exists() and self.log_path.stat().st_size + len(payload) > self.max_bytes:
            for number in range(self.backup_count, 0, -1):
                source = self.log_path if number == 1 else Path(f"{self.log_path}.{number - 1}")
                if source.exists():
                    source.replace(Path(f"{self.log_path}.{number}"))
        with self.log_path.open("ab") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())

    def recover_interrupted(self) -> int:
        """Call once at startup with exclusive ownership, never during an active run."""
        rows = self.db.execute(
            "SELECT body_json FROM audit_events AS start WHERE event IN "
            "('request.started', 'llm.started', 'tool.requested') AND NOT EXISTS "
            "(SELECT 1 FROM audit_events AS finish WHERE finish.run_id = start.run_id "
            "AND finish.operation_id = start.operation_id AND finish.event LIKE '%.finished')"
            " ORDER BY sequence",
        ).fetchall()
        for row in rows:
            start = AuditEvent.model_validate_json(row[0])
            now = datetime.now(UTC)
            self.record(
                AuditEvent(
                    event=_STARTS[start.event],
                    session_id=start.session_id,
                    run_id=start.run_id,
                    operation_id=start.operation_id,
                    trace_id=start.trace_id,
                    span_id=start.span_id,
                    timestamp=now,
                    status="interrupted",
                    duration_ms=max(0, int((now - start.timestamp).total_seconds() * 1000)),
                    details={
                        **start.details,
                        "reason": "Recovered unfinished operation after restart.",
                    },
                )
            )
        return len(rows)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
