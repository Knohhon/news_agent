import asyncio
import json
from dataclasses import asdict
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from news_assistant.application.smoke import run_smoke
from news_assistant.telemetry.audit import AuditJournal
from news_assistant.telemetry.exporter import RemoteDelivery
from news_assistant.telemetry.langfuse_exporter import (
    LangfuseCredentials,
    LangfuseExporter,
    TelemetrySetupError,
)
from news_assistant.telemetry.tracing import Telemetry


def credentials():
    # SDK resource registry is keyed by public key: isolate providers in tests.
    return LangfuseCredentials("https://example.invalid", f"pk-{uuid4().hex}", "test-secret")


def test_official_sdk_exports_real_otel_tree_without_network(tmp_path):
    sink = InMemorySpanExporter()
    exporter = LangfuseExporter(credentials(), span_exporter=sink)
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, RemoteDelivery(exporter))
        try:
            result = asyncio.run(run_smoke(telemetry))
        finally:
            assert telemetry.close()
        events = [
            json.loads(row[0]) for row in journal.db.execute("SELECT body_json FROM audit_events")
        ]
    spans = sink.get_finished_spans()
    assert len(spans) == 6
    assert exporter.acknowledged == 6
    assert {f"{span.context.trace_id:032x}" for span in spans} == {result.context.trace_id}
    by_id = {f"{span.context.span_id:016x}": span for span in spans}
    root = by_id[result.context.request_span_id]
    assert root.parent is None
    assert sum(bool(s.attributes.get("langfuse.internal.is_app_root")) for s in spans) == 1
    assert root.attributes["session.id"] == result.context.session_id
    assert sum(s.attributes["langfuse.observation.type"] == "generation" for s in spans) == 2
    assert sum(s.attributes["langfuse.observation.type"] == "tool" for s in spans) == 3
    generations = [s for s in spans if s.attributes["langfuse.observation.type"] == "generation"]
    assert all(s.parent.span_id == root.context.span_id for s in generations)
    first = next(s for s in generations if s.attributes["langfuse.observation.metadata.round"] == 1)
    tools = [s for s in spans if s.attributes["langfuse.observation.type"] == "tool"]
    assert all(s.parent.span_id == first.context.span_id for s in tools)
    for event in events:
        span = by_id[event["span_id"]]
        timestamp = datetime.fromisoformat(event["timestamp"]).timestamp()
        expected = int(timestamp * 1_000_000_000)
        if event["status"] is None:
            assert span.start_time == expected
        else:
            assert span.end_time == expected
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes


class RejectingTransport(SpanExporter):
    def export(self, spans):
        return SpanExportResult.FAILURE

    def shutdown(self):
        pass


def test_transport_rejection_is_not_reported_as_success(tmp_path):
    exporter = LangfuseExporter(credentials(), span_exporter=RejectingTransport())
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, RemoteDelivery(exporter))
        asyncio.run(run_smoke(telemetry))
        assert not telemetry.close()
        assert exporter.acknowledged == 0
        assert telemetry.state == "degraded"
        assert "EXPORT_FAILED" in journal.log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "endpoint",
    ["", "file:///tmp/x", "https://user:secret@example.com", "https://example.com?token=x"],
)
def test_invalid_endpoints_fail_without_exposing_values(endpoint):
    with pytest.raises(TelemetrySetupError) as error:
        LangfuseCredentials(endpoint, "public-private", "secret-private")
    assert "secret" not in str(error.value).lower()
    assert "private" not in str(error.value)


def test_credentials_not_in_repr_and_missing_setup_is_explicit():
    value = credentials()
    assert value.secret_key not in repr(value)
    assert value.public_key not in repr(value)
    assert value.secret_key in asdict(value).values()
    with pytest.raises(TelemetrySetupError):
        LangfuseCredentials.from_environment("https://example.com", {})


@pytest.mark.parametrize("damage", [None, "parent", "status", "run", "unfinished", "trace"])
def test_live_confirmation_requires_complete_matching_tree(damage):
    def observation(identifier, kind, parent, status="success", **metadata):
        return SimpleNamespace(
            id=identifier,
            trace_id="trace",
            type=kind,
            parent_observation_id=parent,
            status_message=status,
            end_time=datetime.now(),
            metadata={"run_id": "run", **metadata},
        )

    result = SimpleNamespace(
        data=[
            observation("root", "SPAN", None),
            observation("llm1", "GENERATION", "root", round=1),
            observation("tool1", "TOOL", "llm1"),
            observation("tool2", "TOOL", "llm1", "rejected"),
            observation("tool3", "TOOL", "llm1"),
            observation("llm2", "GENERATION", "root", round=2),
        ],
    )
    target = result.data[2]
    if damage == "parent":
        target.parent_observation_id = "unknown"
    elif damage == "status":
        target.status_message = "error"
    elif damage == "run":
        target.metadata["run_id"] = "other-run"
    elif damage == "unfinished":
        target.end_time = None
    elif damage == "trace":
        target.trace_id = "other-trace"
    assert LangfuseExporter._matches_smoke(result, "trace", "root", "run") == (damage is None)


def test_direct_otlp_exporter_selects_v4_ingestion(monkeypatch):
    from news_assistant.telemetry import langfuse_exporter as module

    captured = {}
    sink = InMemorySpanExporter()

    def transport(**kwargs):
        captured.update(kwargs)
        return sink

    monkeypatch.setattr(module, "OTLPSpanExporter", transport)
    exporter = LangfuseExporter(credentials())
    try:
        assert captured["headers"]["x-langfuse-ingestion-version"] == "4"
        assert captured["endpoint"] == "https://example.invalid/api/public/otel/v1/traces"
    finally:
        exporter.close()


def test_live_verification_uses_bounded_observations_v2_query(monkeypatch):
    calls = []

    def get_many(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data=[])

    exporter = object.__new__(LangfuseExporter)
    exporter.timeout_s = 3
    exporter.client = SimpleNamespace(
        api=SimpleNamespace(observations=SimpleNamespace(get_many=get_many))
    )
    monkeypatch.setattr(exporter, "_matches_smoke", lambda *args: True)
    assert exporter.verify_trace("trace", root_span_id="root", run_id="run", wait_s=1)
    query = calls[0]
    assert query["trace_id"] == "trace"
    assert "metadata" in query["fields"]
    assert query["limit"] == 100
    assert query["to_start_time"] > query["from_start_time"]
