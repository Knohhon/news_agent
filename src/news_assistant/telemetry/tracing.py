"""One audit boundary for requests, generations and executor events."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from pydantic import JsonValue

from news_assistant.telemetry.audit import AuditEvent, AuditJournal, TerminalStatus
from news_assistant.telemetry.exporter import Observation, RemoteDelivery

_HEX_TRACE = re.compile(r"[0-9a-f]{32}")
_HEX_SPAN = re.compile(r"[0-9a-f]{16}")
_COUNTS = {"input", "output", "total", "input_tokens", "output_tokens", "total_tokens"}


def _counts(value: JsonValue) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if k in _COUNTS and type(v) is int and v >= 0}


@dataclass
class Operation:
    operation_id: str
    span_id: str
    status: TerminalStatus = "success"
    details: dict[str, JsonValue] = field(default_factory=dict)


class Telemetry:
    def __init__(
        self,
        journal: AuditJournal,
        delivery: RemoteDelivery | None,
        *,
        capture_content: bool = False,
    ):
        self.journal = journal
        self.delivery = delivery
        self.capture_content = capture_content
        self._active: dict[tuple[str, str], AuditEvent] = {}
        self._last: AuditEvent | None = None

    @property
    def state(self) -> str:
        return self.delivery.state if self.delivery else "not configured"

    def drain_errors(self) -> None:
        if self.delivery is None or self._last is None:
            return
        for failure in self.delivery.errors():
            self.journal.record(
                AuditEvent(
                    event="telemetry.export_error",
                    level="ERROR",
                    session_id=failure.session_id or self._last.session_id,
                    run_id=failure.run_id or self._last.run_id,
                    operation_id=uuid4().hex,
                    trace_id=failure.trace_id or self._last.trace_id,
                    details={
                        "exporter": "remote",
                        "error_code": failure.code,
                        "retryable": True,
                    },
                )
            )

    def record(self, event: AuditEvent) -> None:
        # Every sink failure propagates before remote submission or external work.
        self.journal.record(event)
        self._last = event
        self.drain_errors()
        if event.event == "telemetry.export_error" or self.delivery is None:
            return
        key = (event.run_id, event.operation_id)
        if event.event in {"request.started", "llm.started", "tool.requested"}:
            self._active[key] = event
            return
        start = self._active.pop(key, None)
        if start is None:
            return
        observation = self._observation(start, event)
        if observation is not None:
            self.delivery.submit(observation)
            self.drain_errors()

    def _observation(self, start: AuditEvent, end: AuditEvent) -> Observation | None:
        if (
            not start.trace_id
            or not _HEX_TRACE.fullmatch(start.trace_id)
            or int(start.trace_id, 16) == 0
            or not start.span_id
            or not _HEX_SPAN.fullmatch(start.span_id)
            or int(start.span_id, 16) == 0
        ):
            return None
        details = {**start.details, **end.details}
        parent = details.get("parent_span_id")
        if parent is not None and (
            not isinstance(parent, str) or not _HEX_SPAN.fullmatch(parent) or int(parent, 16) == 0
        ):
            return None
        kind = {"request.started": "span", "llm.started": "generation", "tool.requested": "tool"}[
            start.event
        ]
        # Allowlist values with controlled vocabularies; no arbitrary metadata copying.
        metadata: dict[str, JsonValue] = {
            "session_id": start.session_id,
            "run_id": start.run_id,
            "operation_id": start.operation_id,
            "status": end.status,
            "duration_ms": end.duration_ms,
        }
        for key in ("round", "attempt"):
            value = details.get(key)
            if type(value) is int and value >= 0:
                metadata[key] = value
        for key in ("model", "finish_reason", "error_code", "tool_name"):
            value = details.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", value):
                metadata[key] = self.journal.redactor.text(value)
        metadata["usage"] = _counts(details.get("usage"))
        result = details.get("result_summary")
        if isinstance(result, dict):
            metadata["result_summary"] = {
                k: v for k, v in result.items() if k in {"items", "warnings"} and type(v) is int
            }
        if type(details.get("cache_hit")) is bool:
            metadata["cache_hit"] = details["cache_hit"]
        content = None
        if self.capture_content:
            # Redaction is repeated here before any remote queue sees content.
            content = {
                key: self.journal.redactor.clean(details[key])
                for key in ("input", "output", "args_redacted")
                if key in details
            }
        return Observation(
            trace_id=start.trace_id,
            span_id=start.span_id,
            parent_span_id=parent,
            name={"span": "agent.request", "generation": "llm.complete", "tool": "tool.call"}[kind],
            kind=kind,
            started_ns=int(start.timestamp.timestamp() * 1_000_000_000),
            ended_ns=int(end.timestamp.timestamp() * 1_000_000_000),
            metadata=metadata,
            content=content,
        )

    @contextmanager
    def operation(
        self,
        kind: str,
        *,
        session_id: str,
        run_id: str,
        trace_id: str,
        parent_span_id: str | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> Iterator[Operation]:
        start_name, end_name = {
            "request": ("request.started", "request.finished"),
            "llm": ("llm.started", "llm.finished"),
        }[kind]
        operation = Operation(uuid4().hex, uuid4().hex[:16])
        common = {
            "session_id": session_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "operation_id": operation.operation_id,
            "span_id": operation.span_id,
        }
        initial = {**(details or {}), "parent_span_id": parent_span_id}
        self.record(AuditEvent(event=start_name, details=initial, **common))
        started = monotonic()
        try:
            yield operation
        except asyncio.CancelledError:
            operation.status = "cancelled"
            raise
        except BaseException:
            operation.status = "error"
            raise
        finally:
            self.record(
                AuditEvent(
                    event=end_name,
                    status=operation.status,
                    duration_ms=max(0, int((monotonic() - started) * 1000)),
                    details={**initial, **operation.details},
                    **common,
                )
            )

    def close(self, timeout_s: float = 5) -> bool:
        ok = self.delivery.close(timeout_s) if self.delivery else True
        self.drain_errors()
        return ok
