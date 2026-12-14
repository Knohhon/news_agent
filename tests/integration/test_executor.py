"""Mock handlers against real audit sinks; no provider or network dependencies."""

import asyncio
import json
from dataclasses import replace
from time import monotonic

import pytest

from news_assistant.telemetry.audit import AuditError, AuditJournal
from news_assistant.telemetry.redaction import Redactor
from news_assistant.tools.contracts import ErrorCode, ReadArticleArgs, ToolError, ToolResult
from news_assistant.tools.executor import ExecutionContext, ToolCall, ToolExecutor
from news_assistant.tools.registry import DEFAULT_TOOLS, ToolDefinition, ToolRegistry


@pytest.fixture
def audit(tmp_path):
    with AuditJournal(
        tmp_path / "audit.sqlite3",
        tmp_path / "agent.jsonl",
        redactor=Redactor(("sensitive-example",)),
    ) as journal:
        yield journal


def context(**kwargs):
    return ExecutionContext(
        session_id="s1", run_id="r1", llm_call_id="llm1", trace_id="trace1", **kwargs
    )


def call(call_id="provider1", args='{"source_id": "src_1"}', name="read_article"):
    return ToolCall(id=call_id, name=name, arguments=args)


def executor(audit, handler, *, timeout=1, **kwargs):
    definition = ToolDefinition(
        "read_article", "Mock article.", ReadArticleArgs, timeout_s=timeout, handler=handler
    )
    return ToolExecutor(ToolRegistry((definition,)), audit, run_id="r1", **kwargs)


def events(audit):
    return [
        json.loads(row[0])
        for row in audit.db.execute("SELECT body_json FROM audit_events ORDER BY sequence")
    ]


async def success(args):
    return ToolResult(ok=True, data=[{"source_id": args.source_id, "text": "Mock evidence."}])


def test_handler_runs_after_durable_audit_and_returns_correlated_message(audit):
    async def handler(args):
        assert isinstance(args, ReadArticleArgs)
        assert len(events(audit)) == 1
        requested = events(audit)[0]
        assert requested["event"] == "tool.requested"
        assert audit.db.execute("SELECT jsonl_pending FROM audit_events").fetchone()[0] == 0
        return await success(args)

    result = asyncio.run(executor(audit, handler).execute(call(), context()))
    message = result.as_message()
    assert message["tool_call_id"] == "provider1"
    assert message["role"] == "tool"
    assert json.loads(message["content"])["ok"] is True
    start, finish = events(audit)
    assert start["operation_id"] == finish["operation_id"]
    assert finish["trace_id"] == "trace1"
    assert finish["status"] == "success"
    assert finish["duration_ms"] >= 0
    assert finish["details"]["provider_tool_call_id"] == "provider1"
    assert finish["details"]["llm_call_id"] == "llm1"
    assert "Mock evidence" not in json.dumps(events(audit))


@pytest.mark.parametrize(
    ("name", "raw", "code"),
    [
        ("unknown", "{}", ErrorCode.NOT_FOUND),
        ("read_article", "{sensitive-example", ErrorCode.INVALID_ARGUMENTS),
        ("read_article", '{"url":"sensitive-example"}', ErrorCode.INVALID_ARGUMENTS),
        ("read_article", "null", ErrorCode.INVALID_ARGUMENTS),
        ("read_article", " " * 16_385, ErrorCode.INVALID_ARGUMENTS),
        ("read_article", '{"source_id": NaN}', ErrorCode.INVALID_ARGUMENTS),
        ("read_article", "\ud800", ErrorCode.INVALID_ARGUMENTS),
    ],
)
def test_rejections_are_audited_without_running_handler(audit, name, raw, code):
    invoked = []

    async def handler(args):
        invoked.append(args)
        return await success(args)

    result = asyncio.run(executor(audit, handler).execute(call(name=name, args=raw), context()))
    assert result.result.error.code == code
    assert not invoked
    assert [item["event"] for item in events(audit)] == ["tool.requested", "tool.finished"]
    assert events(audit)[-1]["status"] == "rejected"
    assert "sensitive-example" not in json.dumps(events(audit))


def test_declared_but_unavailable_tool_is_rejected(audit):
    worker = ToolExecutor(ToolRegistry(), audit, run_id="r1")
    result = asyncio.run(worker.execute(call(), context()))
    assert result.result.error.code == ErrorCode.NOT_FOUND
    assert events(audit)[-1]["status"] == "rejected"


def test_start_audit_failure_blocks_handler(audit, monkeypatch):
    invoked = []

    async def handler(args):
        invoked.append(args)
        return await success(args)

    def failed_record(event):
        raise AuditError("Simulated failure")

    monkeypatch.setattr(audit, "record", failed_record)
    with pytest.raises(AuditError):
        asyncio.run(executor(audit, handler).execute(call(), context()))
    assert not invoked


def test_terminal_audit_failure_propagates_instead_of_success(audit, monkeypatch):
    original = audit.record

    def failed_finish(event):
        if event.event == "tool.finished":
            raise AuditError("Simulated terminal failure")
        original(event)

    monkeypatch.setattr(audit, "record", failed_finish)
    with pytest.raises(AuditError, match="terminal failure"):
        asyncio.run(executor(audit, success).execute(call(), context()))
    assert len(events(audit)) == 1


def test_handler_exception_becomes_safe_internal_error(audit):
    async def broken(args):
        raise RuntimeError("sensitive-example")

    result = asyncio.run(executor(audit, broken).execute(call(), context()))
    assert result.result.error.code == ErrorCode.INTERNAL_ERROR
    assert "sensitive-example" not in result.as_message()["content"]
    assert "sensitive-example" not in json.dumps(events(audit))
    assert events(audit)[-1]["status"] == "error"


def test_timeout_cancels_handler_and_closes_tasks(audit):
    async def scenario():
        stopped = asyncio.Event()

        async def slow(args):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        result = await executor(audit, slow, timeout=0.01).execute(call(), context())
        assert stopped.is_set()
        assert result.result.error.code == ErrorCode.TIMEOUT
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())
    assert events(audit)[-1]["status"] == "error"
    assert events(audit)[-1]["details"]["error_code"] == "TIMEOUT"


@pytest.mark.parametrize("task_cancel", [False, True])
def test_running_cancellation_stops_handler_and_audits_final_status(audit, task_cancel):
    async def scenario():
        started, stopped, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow(args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = asyncio.create_task(executor(audit, slow).execute(call(), context(), cancel=cancel))
        await asyncio.wait_for(started.wait(), timeout=5)
        if task_cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            cancel.set()
            result = await task
            assert result.result.error.code == ErrorCode.CANCELLED
        assert stopped.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())
    assert events(audit)[-1]["status"] == "cancelled"
    assert events(audit)[-1]["details"]["error_code"] == "CANCELLED"


def test_pre_cancelled_call_is_recorded_without_invoking_handler(audit):
    async def scenario():
        cancel = asyncio.Event()
        cancel.set()

        async def should_not_run(args):
            pytest.fail("Cancelled handler was invoked")

        result = await executor(audit, should_not_run).execute(call(), context(), cancel=cancel)
        assert result.result.error.code == ErrorCode.CANCELLED

    asyncio.run(scenario())
    assert events(audit)[-1]["status"] == "cancelled"


def test_call_limit_counts_rejected_attempts_and_audits_exhausted_call(audit):
    async def scenario():
        worker = executor(audit, success, max_calls=1)
        await worker.execute(call(args="{}"), context())
        result = await worker.execute(call("provider2"), context())
        assert result.result.error.code == ErrorCode.BUDGET_EXCEEDED

    asyncio.run(scenario())
    assert len(events(audit)) == 4
    assert events(audit)[-1]["status"] == "rejected"


def test_expired_deadline_blocks_handler(audit):
    worker = executor(audit, success)
    worker.deadline = monotonic() - 1
    result = asyncio.run(worker.execute(call(), context()))
    assert result.result.error.code == ErrorCode.BUDGET_EXCEEDED


def test_run_deadline_limits_wait_for_handler(audit):
    async def never(args):
        await asyncio.Event().wait()

    # A durable audit write can exceed 10 ms under Docker/Windows I/O load.
    # Keep the run deadline below the handler's 1 s timeout without racing fsync.
    result = asyncio.run(executor(audit, never, deadline_s=0.5).execute(call(), context()))
    assert result.result.error.code == ErrorCode.TIMEOUT


def test_normalized_duplicates_and_reused_provider_ids_are_not_executed(audit):
    invoked = []

    async def handler(args):
        invoked.append(args)
        return await success(args)

    async def scenario():
        worker = executor(audit, handler)
        first = await worker.execute(call(), context())
        duplicate = await worker.execute(call("provider2", '{ "source_id" : "src_1" }'), context())
        reused_id = await worker.execute(call(args='{"source_id": "src_2"}'), context())
        assert first.result.ok
        assert duplicate.result.error.code == ErrorCode.DUPLICATE_CALL
        assert reused_id.result.error.code == ErrorCode.DUPLICATE_CALL

    asyncio.run(scenario())
    assert len(invoked) == 1
    assert len(events(audit)) == 6
    assert len({item["operation_id"] for item in events(audit)}) == 3


@pytest.mark.parametrize("mode", ["large", "dict", "invalid_model"])
def test_bad_handler_output_never_reaches_model(audit, mode):
    async def broken(args):
        if mode == "large":
            return ToolResult(ok=True, data=["x" * 70_000])
        if mode == "dict":
            return {"ok": True}
        return ToolResult.model_construct(ok=False, data=[], warnings=[], error=None)

    result = asyncio.run(executor(audit, broken).execute(call(), context()))
    assert result.result.error.code == ErrorCode.INTERNAL_ERROR
    assert len(result.as_message()["content"]) < 256


@pytest.mark.parametrize(
    ("result", "expected_status"),
    [
        (ToolResult(ok=True, warnings=["One source unavailable"]), "partial"),
        (
            ToolResult(
                ok=False,
                error=ToolError(
                    code=ErrorCode.RATE_LIMITED, message="Rate limited", retryable=True
                ),
            ),
            "error",
        ),
    ],
)
def test_partial_and_provider_failures_preserve_result_without_retry(
    audit, result, expected_status
):
    invoked = []

    async def handler(args):
        invoked.append(args)
        return result

    executed = asyncio.run(executor(audit, handler).execute(call(), context()))
    assert executed.result == result
    assert len(invoked) == 1
    assert events(audit)[-1]["status"] == expected_status


def test_parallel_requests_execute_handlers_sequentially(audit):
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        order = []

        async def handler(args):
            order.append(args.source_id)
            if args.source_id == "src_1":
                started.set()
                await release.wait()
            return await success(args)

        worker = executor(audit, handler, timeout=5)
        first = asyncio.create_task(worker.execute(call(), context()))
        await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(
            worker.execute(call("provider2", '{"source_id": "src_2"}'), context())
        )
        await asyncio.sleep(0)
        assert order == ["src_1"]
        release.set()
        results = await asyncio.gather(first, second)
        assert all(item.result.ok for item in results)
        assert order == ["src_1", "src_2"]

    asyncio.run(scenario())
    assert len(events(audit)) == 4


def test_executor_cannot_be_shared_between_runs(audit):
    worker = executor(audit, success)
    wrong_context = context().model_copy(update={"run_id": "different-run"})
    with pytest.raises(ValueError, match="different run"):
        asyncio.run(worker.execute(call(), wrong_context))
    assert not events(audit)


def test_only_bound_handlers_are_advertised():
    bound = replace(DEFAULT_TOOLS[2], handler=success)
    registry = ToolRegistry((*DEFAULT_TOOLS[:2], bound))
    assert [schema["function"]["name"] for schema in registry.available_schemas()] == [
        "read_article"
    ]
    assert ToolRegistry().available_schemas() == []


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_bad_tool_timeouts_are_rejected(timeout):
    with pytest.raises(ValueError, match="positive and finite"):
        replace(DEFAULT_TOOLS[0], timeout_s=timeout)


def test_synchronous_handlers_are_rejected():
    with pytest.raises(ValueError, match="asynchronous"):
        replace(DEFAULT_TOOLS[0], handler=lambda args: ToolResult(ok=True))


def test_default_arguments_participate_in_duplicate_detection(audit):
    from news_assistant.tools.contracts import SearchRSSArgs

    async def handler(args):
        return ToolResult(ok=True)

    async def scenario():
        definition = ToolDefinition("search_rss", "Mock RSS.", SearchRSSArgs, handler=handler)
        worker = ToolExecutor(ToolRegistry((definition,)), audit, run_id="r1")
        args = {"since": "2026-11-29T00:00:00Z", "until": "2026-11-30T00:00:00Z"}
        first = await worker.execute(call(name="search_rss", args=json.dumps(args)), context())
        second = await worker.execute(
            call("provider2", name="search_rss", args=json.dumps({**args, "limit": 10})), context()
        )
        assert first.result.ok
        assert second.result.error.code == ErrorCode.DUPLICATE_CALL

    asyncio.run(scenario())


def test_cancellation_of_queued_call_does_not_invoke_handler(audit):
    async def scenario():
        started, release, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
        invoked = []

        async def handler(args):
            invoked.append(args.source_id)
            started.set()
            await release.wait()
            return await success(args)

        worker = executor(audit, handler, timeout=5)
        first = asyncio.create_task(worker.execute(call(), context()))
        await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(
            worker.execute(call("provider2", '{"source_id":"src_2"}'), context(), cancel=cancel)
        )
        await asyncio.sleep(0)
        cancel.set()
        cancelled = await asyncio.wait_for(second, timeout=5)
        assert cancelled.result.error.code == ErrorCode.CANCELLED
        release.set()
        assert (await first).result.ok
        assert invoked == ["src_1"]
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())
    assert [item["status"] for item in events(audit) if item["event"] == "tool.finished"] == [
        "cancelled",
        "success",
    ]


def test_audit_failure_inside_handler_is_not_wrapped(audit):
    async def handler(args):
        raise AuditError("Simulated internal audit failure")

    with pytest.raises(AuditError, match="internal audit failure"):
        asyncio.run(executor(audit, handler).execute(call(), context()))
    assert events(audit)[-1]["status"] == "error"


def test_separate_model_rounds_share_run_duplicate_history(audit):
    async def scenario():
        worker = executor(audit, success)
        await worker.execute(call(), context())
        next_round = context().model_copy(update={"llm_call_id": "llm2"})
        result = await worker.execute(call("provider2"), next_round)
        assert result.result.error.code == ErrorCode.DUPLICATE_CALL

    asyncio.run(scenario())
    assert events(audit)[-1]["details"]["llm_call_id"] == "llm2"


def test_escaped_invalid_unicode_cannot_break_diagnostic_write(audit):
    result = asyncio.run(
        executor(audit, success).execute(call(args='{"unknown":"\\ud800"}'), context())
    )
    assert result.result.error.code == ErrorCode.INVALID_ARGUMENTS
    assert len(events(audit)) == 2
