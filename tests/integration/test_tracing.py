import asyncio
import json
from dataclasses import asdict
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest

from news_assistant.application.runner import RequestRunner
from news_assistant.application.smoke import run_smoke
from news_assistant.telemetry.audit import AuditError, AuditJournal
from news_assistant.telemetry.exporter import MemoryExporter, RemoteDelivery
from news_assistant.telemetry.redaction import Redactor
from news_assistant.telemetry.tracing import Telemetry


@pytest.fixture
def journal(tmp_path):
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as value:
        yield value


def rows(journal):
    return [json.loads(row[0]) for row in journal.db.execute("SELECT body_json FROM audit_events")]


def test_full_bootstrap_tree_matches_both_local_sinks(journal):
    exporter = MemoryExporter()
    telemetry = Telemetry(journal, RemoteDelivery(exporter))
    try:
        result = asyncio.run(run_smoke(telemetry))
    finally:
        assert telemetry.close()
    events = rows(journal)
    log = [json.loads(line) for line in journal.log_path.read_text(encoding="utf-8").splitlines()]
    assert log == events
    assert len(events) == 12
    assert len(exporter.observations) == 6
    by_id = {span.span_id: span for span in exporter.observations}
    root = by_id[result.context.request_span_id]
    assert root.parent_span_id is None
    assert root.metadata["status"] == "success"
    generations = [span for span in by_id.values() if span.kind == "generation"]
    tools = [span for span in by_id.values() if span.kind == "tool"]
    assert len(generations) == 2
    assert len(tools) == 3
    assert {span.parent_span_id for span in generations} == {root.span_id}
    first = next(span for span in generations if span.metadata["round"] == 1)
    assert {span.parent_span_id for span in tools} == {first.span_id}
    assert [span.metadata["status"] for span in tools] == ["success", "rejected", "success"]
    assert {span.trace_id for span in by_id.values()} == {result.context.trace_id}
    assert all(span.content is None for span in by_id.values())
    for event in events:
        span = by_id[event["span_id"]]
        assert event["trace_id"] == span.trace_id
        assert event["operation_id"] == span.metadata["operation_id"]
        if event["status"] is not None:
            assert span.metadata["status"] == event["status"]


@pytest.mark.parametrize("capture", [False, True])
def test_remote_content_opt_in_is_redacted_before_queue(journal, capture):
    exporter = MemoryExporter()
    journal.redactor = Redactor(secrets=("private-value",))
    telemetry = Telemetry(journal, RemoteDelivery(exporter), capture_content=capture)

    async def workflow(context):
        return (
            "private-value sk-example\n"
            "/srv/Alice Smith/private.txt\n"
            "C:\\Users\\Alice Smith\\notes.txt"
        )

    try:
        asyncio.run(RequestRunner(telemetry).run("private-value secret request", workflow))
    finally:
        assert telemetry.close()
    remote = json.dumps(asdict(exporter.observations[0]))
    assert "private-value" not in remote
    assert "sk-example" not in remote
    assert "Alice" not in remote
    assert "Smith" not in remote
    if capture:
        assert "REDACTED" in remote
    else:
        assert "secret request" not in remote
    assert "private-value" not in journal.log_path.read_text(encoding="utf-8")


class FailingExporter:
    def export(self, observation):
        raise RuntimeError("credential-private-value")

    def close(self):
        pass


def test_remote_failure_does_not_stop_request_and_is_logged_locally(journal):
    telemetry = Telemetry(journal, RemoteDelivery(FailingExporter()))
    result = asyncio.run(run_smoke(telemetry))
    assert result.status == "success"
    assert not telemetry.close()
    assert telemetry.state == "degraded"
    events = rows(journal)
    diagnostics = [event for event in events if event["event"] == "telemetry.export_error"]
    assert diagnostics
    assert {event["details"]["error_code"] for event in diagnostics} == {"EXPORT_FAILED"}
    assert "credential-private-value" not in journal.log_path.read_text(encoding="utf-8")
    assert sum(event["event"] == "request.finished" for event in events) == 1


def test_delayed_export_errors_keep_their_original_run_correlation(journal):
    entered, release = Event(), Event()

    class DelayedFailure(FailingExporter):
        def export(self, observation):
            entered.set()
            assert release.wait(5)
            super().export(observation)

    telemetry = Telemetry(journal, RemoteDelivery(DelayedFailure()))

    async def workflow(context):
        return "ok"

    runner = RequestRunner(telemetry)
    try:
        first = asyncio.run(runner.run("first", workflow))
        assert entered.wait(1)
        second = asyncio.run(runner.run("second", workflow))
    finally:
        release.set()
        assert not telemetry.close()
    diagnostics = [event for event in rows(journal) if event["event"] == "telemetry.export_error"]
    assert {(event["run_id"], event["trace_id"]) for event in diagnostics} == {
        (first.context.run_id, first.context.trace_id),
        (second.context.run_id, second.context.trace_id),
    }


@pytest.mark.parametrize("terminal_failure", [False, True])
def test_local_failure_blocks_external_work_or_success(journal, monkeypatch, terminal_failure):
    exporter = MemoryExporter()
    telemetry = Telemetry(journal, RemoteDelivery(exporter))
    original = journal.record
    invoked = []

    def record(event):
        if (event.event == "request.finished") == terminal_failure:
            raise AuditError("Sink failed")
        original(event)

    async def workflow(context):
        invoked.append(context)
        return "result"

    monkeypatch.setattr(journal, "record", record)
    try:
        with pytest.raises(AuditError):
            asyncio.run(RequestRunner(telemetry).run("request", workflow))
    finally:
        assert telemetry.close()
    assert bool(invoked) == terminal_failure
    assert not exporter.observations


@pytest.mark.parametrize("exception", [RuntimeError, asyncio.CancelledError])
def test_request_and_generation_close_on_error_and_cancellation(journal, exception):
    exporter = MemoryExporter()
    telemetry = Telemetry(journal, RemoteDelivery(exporter))

    async def workflow(context):
        with telemetry.operation(
            "llm",
            session_id=context.session_id,
            run_id=context.run_id,
            trace_id=context.trace_id,
            parent_span_id=context.request_span_id,
        ):
            raise exception()

    try:
        with pytest.raises(exception):
            asyncio.run(RequestRunner(telemetry).run("request", workflow))
    finally:
        assert telemetry.close()
    status = "cancelled" if exception is asyncio.CancelledError else "error"
    assert len(exporter.observations) == 2
    assert {span.metadata["status"] for span in exporter.observations} == {status}
    assert not telemetry._active


def test_follow_up_reuses_session_but_creates_new_root(journal):
    exporter = MemoryExporter()
    telemetry = Telemetry(journal, RemoteDelivery(exporter))

    async def workflow(context):
        return "ok"

    async def scenario():
        runner = RequestRunner(telemetry)
        first = await runner.run("first", workflow)
        second = await runner.run("second", workflow, session_id=first.context.session_id)
        return first, second

    try:
        first, second = asyncio.run(scenario())
    finally:
        assert telemetry.close()
    assert first.context.session_id == second.context.session_id
    assert first.context.run_id != second.context.run_id
    assert first.context.trace_id != second.context.trace_id
    assert len(exporter.observations) == 2


def test_queue_saturation_and_bounded_exit_do_not_block_caller(journal):
    entered, release = Event(), Event()

    class BlockingExporter(MemoryExporter):
        def export(self, observation):
            entered.set()
            assert release.wait(5)
            super().export(observation)

    delivery = RemoteDelivery(BlockingExporter(), capacity=1)
    telemetry = Telemetry(journal, delivery)

    def operation():
        with telemetry.operation(
            "request", session_id=uuid4().hex, run_id=uuid4().hex, trace_id=uuid4().hex
        ):
            pass

    try:
        operation()
        assert entered.wait(1)
        operation()
        operation()
        started = monotonic()
        assert not telemetry.close(timeout_s=0.01)
        assert monotonic() - started < 1
        codes = {
            event["details"]["error_code"]
            for event in rows(journal)
            if event["event"] == "telemetry.export_error"
        }
        assert codes == {"EXPORT_QUEUE_FULL", "EXPORT_FLUSH_TIMEOUT"}
    finally:
        release.set()
        delivery.close(timeout_s=2)


def test_missing_exporter_is_explicit_and_local_work_still_runs(journal):
    telemetry = Telemetry(journal, None)
    assert telemetry.state == "not configured"
    asyncio.run(run_smoke(telemetry))
    assert telemetry.close()
    assert len(rows(journal)) == 12


@pytest.mark.parametrize("output", [object(), float("nan")])
def test_invalid_workflow_output_closes_request_as_error(journal, output):
    telemetry = Telemetry(journal, None)

    async def workflow(context):
        return output

    with pytest.raises(ValueError):
        asyncio.run(RequestRunner(telemetry).run("request", workflow))
    assert rows(journal)[-1]["event"] == "request.finished"
    assert rows(journal)[-1]["status"] == "error"
