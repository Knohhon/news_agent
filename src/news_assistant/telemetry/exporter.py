"""Bounded best-effort remote delivery; SQLite is never accessed by the worker."""

import math
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import Literal, Protocol

from pydantic import JsonValue


@dataclass(frozen=True)
class Observation:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: Literal["span", "generation", "tool"]
    started_ns: int
    ended_ns: int
    metadata: dict[str, JsonValue]
    content: dict[str, JsonValue] | None = None


class Exporter(Protocol):
    def export(self, observation: Observation) -> None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class ExportFailure:
    code: str
    session_id: str | None
    run_id: str | None
    trace_id: str | None


class MemoryExporter:
    """Explicit offline profile; never constructs a network client."""

    def __init__(self) -> None:
        self.observations: list[Observation] = []

    def export(self, observation: Observation) -> None:
        self.observations.append(observation)

    def close(self) -> None:
        pass


class RemoteDelivery:
    def __init__(self, exporter: Exporter, *, capacity: int = 128):
        if capacity < 1:
            raise ValueError("Queue capacity must be positive.")
        self._exporter = exporter
        self._queue: Queue[Observation] = Queue(maxsize=capacity)
        self._errors: Queue[ExportFailure] = Queue(maxsize=capacity)
        self._stop = Event()
        self._failed = Event()
        self._lock = Lock()
        self._closed = False
        self._worker = Thread(target=self._work, name="telemetry-export", daemon=True)
        self._worker.start()

    @property
    def state(self) -> str:
        # "ready" means no known failure, never proof of remote visibility.
        return "degraded" if self._failed.is_set() else "ready"

    def _error(self, code: str, observation: Observation | None = None) -> None:
        self._failed.set()
        try:
            self._errors.put_nowait(
                ExportFailure(
                    code,
                    observation.metadata["session_id"] if observation else None,
                    observation.metadata["run_id"] if observation else None,
                    observation.trace_id if observation else None,
                )
            )
        except Full:
            pass

    def errors(self) -> list[ExportFailure]:
        errors = []
        while True:
            try:
                errors.append(self._errors.get_nowait())
            except Empty:
                return errors

    def submit(self, observation: Observation) -> None:
        with self._lock:
            if self._closed:
                self._error("EXPORT_CLOSED", observation)
                return
            try:
                self._queue.put_nowait(observation)
            except Full:
                self._error("EXPORT_QUEUE_FULL", observation)

    def _work(self) -> None:
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    observation = self._queue.get(timeout=0.05)
                except Empty:
                    continue
                try:
                    self._exporter.export(observation)
                except Exception:
                    # Exception strings may contain credentials, URLs or content.
                    self._error("EXPORT_FAILED", observation)
                finally:
                    self._queue.task_done()
        finally:
            try:
                self._exporter.close()
            except Exception:
                self._error("EXPORT_CLOSE_FAILED")

    def close(self, timeout_s: float = 5) -> bool:
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("Flush timeout must be finite and nonnegative.")
        with self._lock:
            self._closed = True
            self._stop.set()
        self._worker.join(timeout=timeout_s)
        if self._worker.is_alive():
            self._error("EXPORT_FLUSH_TIMEOUT")
            return False
        return not self._failed.is_set()
