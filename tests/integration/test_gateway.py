import asyncio
import json

import pytest

from news_assistant.application.runner import RequestRunner
from news_assistant.providers.gateway import ModelGateway, ModelReply
from news_assistant.telemetry.audit import AuditError, AuditJournal
from news_assistant.telemetry.exporter import MemoryExporter, RemoteDelivery
from news_assistant.telemetry.tracing import Telemetry


def test_failed_attempt_and_retry_are_distinct_generations(tmp_path):
    exporter = MemoryExporter()

    class Provider:
        def __init__(self):
            self.calls = 0

        async def complete(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("private-provider-diagnostics")
            return ModelReply(content="final answer", input_tokens=12, output_tokens=7)

    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, RemoteDelivery(exporter))
        provider = Provider()
        gateway = ModelGateway(provider, telemetry)

        async def workflow(context):
            kwargs = {
                "model": "mock-model",
                "messages": [{"role": "user", "content": "sensitive request"}],
                "tools": [],
                "round_number": 1,
            }
            with pytest.raises(TimeoutError):
                await gateway.complete(context, **kwargs)
            result = await gateway.complete(context, attempt=2, **kwargs)
            return result.reply.content

        try:
            result = asyncio.run(RequestRunner(telemetry).run("request", workflow))
        finally:
            assert telemetry.close()
        assert result.output == "final answer"
        assert "private-provider-diagnostics" not in journal.log_path.read_text(encoding="utf-8")
    generations = [o for o in exporter.observations if o.kind == "generation"]
    assert len(generations) == 2
    assert generations[0].span_id != generations[1].span_id
    assert generations[0].metadata["operation_id"] != generations[1].metadata["operation_id"]
    assert [g.metadata["attempt"] for g in generations] == [1, 2]
    assert [g.metadata["status"] for g in generations] == ["error", "success"]
    assert generations[1].metadata["usage"] == {"input": 12, "output": 7}
    assert "sensitive request" not in json.dumps([o.metadata for o in exporter.observations])


@pytest.mark.parametrize("terminal_failure", [False, True])
def test_gateway_audit_failure_blocks_provider_or_success(tmp_path, monkeypatch, terminal_failure):
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, None)
        invoked = []

        class Provider:
            async def complete(self, **kwargs):
                invoked.append(True)
                return ModelReply(content="ok")

        original = journal.record
        failed_event = "llm.finished" if terminal_failure else "llm.started"

        def record(event):
            if event.event == failed_event:
                raise AuditError("Sink failure")
            original(event)

        monkeypatch.setattr(journal, "record", record)

        async def workflow(context):
            return await ModelGateway(Provider(), telemetry).complete(
                context, model="mock", messages=[], tools=[], round_number=1
            )

        with pytest.raises(AuditError):
            asyncio.run(RequestRunner(telemetry).run("request", workflow))
        assert bool(invoked) == terminal_failure


@pytest.mark.parametrize("invalid_output", [True, False])
def test_gateway_invalid_output_and_task_cancel_close_generation(tmp_path, invalid_output):
    entered = asyncio.Event()
    exporter = MemoryExporter()

    class Provider:
        async def complete(self, **kwargs):
            if invalid_output:
                return "invalid"
            entered.set()
            await asyncio.Event().wait()

    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, RemoteDelivery(exporter))

        async def workflow(context):
            return await ModelGateway(Provider(), telemetry).complete(
                context, model="mock", messages=[], tools=[], round_number=1
            )

        async def scenario():
            task = asyncio.create_task(RequestRunner(telemetry).run("request", workflow))
            if not invalid_output:
                await entered.wait()
                task.cancel()
            with pytest.raises(TypeError if invalid_output else asyncio.CancelledError):
                await task

        try:
            asyncio.run(scenario())
        finally:
            assert telemetry.close()
    assert len(exporter.observations) == 2
    assert {o.metadata["status"] for o in exporter.observations} == {
        "error" if invalid_output else "cancelled"
    }
