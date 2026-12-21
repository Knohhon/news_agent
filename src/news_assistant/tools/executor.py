"""Per-run tool execution with mandatory local audit and cooperative cancellation."""

import asyncio
import hashlib
import json
import math
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from pydantic import ConfigDict, Field, JsonValue

from news_assistant.telemetry.audit import AuditError, AuditEvent, AuditSink, TerminalStatus
from news_assistant.tools.contracts import Contract, ErrorCode, ToolError, ToolResult
from news_assistant.tools.registry import ToolDefinition, ToolRegistry


class ToolCall(Contract):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    arguments: str


class ExecutionContext(Contract):
    model_config = ConfigDict(frozen=True)

    session_id: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    llm_call_id: str | None = Field(min_length=1, max_length=200)
    trace_id: str | None = None
    parent_span_id: str | None = None


@dataclass(frozen=True)
class ToolExecution:
    call_id: str
    result: ToolResult

    def as_message(self) -> dict[str, str]:
        return {
            "role": "tool",
            "tool_call_id": self.call_id,
            "content": self.result.model_dump_json(),
        }


def _failure(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(ok=False, error=ToolError(code=code, message=message))


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON constant.")


def _argument_summary(raw: str) -> JsonValue:
    """Malformed or oversized JSON never enters the diagnostic free-text path."""
    try:
        size = len(raw.encode("utf-8"))
        if size > 16_384:
            return {"omitted": "oversized", "bytes": size}
        return json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        return {"omitted": "invalid_json_or_encoding"}


class ToolExecutor:
    """One instance per run, on the audit journal's owning event-loop thread.

    Handlers must yield to asyncio and propagate cancellation. The executor never
    retries failures or applies feedback to storage. A controller owns user consent.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        audit: AuditSink,
        *,
        run_id: str,
        max_calls: int = 16,
        deadline_s: float = 90,
        max_output_bytes: int = 65_536,
    ):
        if not run_id or max_calls < 1 or max_output_bytes < 256:
            raise ValueError("Invalid executor limits or run ID.")
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            raise ValueError("Deadline must be positive and finite.")
        self.registry = registry
        self.audit = audit
        self.run_id = run_id
        self.max_calls = max_calls
        self.max_output_bytes = max_output_bytes
        self.deadline = monotonic() + deadline_s
        self._calls = 0
        self._seen_arguments: set[str] = set()
        self._seen_ids: set[str] = set()
        self._lock = asyncio.Lock()

    async def execute(
        self,
        call: ToolCall,
        context: ExecutionContext,
        *,
        cancel: asyncio.Event | None = None,
        allow_dispatch: bool = True,
    ) -> ToolExecution:
        if context.run_id != self.run_id:
            raise ValueError("Executor belongs to a different run.")
        operation_id = uuid4().hex
        span_id = uuid4().hex[:16]
        started = monotonic()
        details = {
            "tool_call_id": operation_id,
            "provider_tool_call_id": call.id,
            "llm_call_id": context.llm_call_id,
            "tool_name": call.name,
            "parent_span_id": context.parent_span_id,
        }
        self.audit.record(
            AuditEvent(
                event="tool.requested",
                session_id=context.session_id,
                run_id=context.run_id,
                operation_id=operation_id,
                trace_id=context.trace_id,
                span_id=span_id,
                details={**details, "args_redacted": _argument_summary(call.arguments)},
            )
        )
        result = _failure(ErrorCode.INTERNAL_ERROR, "Tool execution failed.")
        status: TerminalStatus = "error"
        try:
            result, status = await self._dispatch(call, cancel, allow_dispatch)
        except asyncio.CancelledError:
            result = _failure(ErrorCode.CANCELLED, "Tool execution cancelled.")
            status = "cancelled"
            raise
        except TimeoutError:
            result = _failure(ErrorCode.TIMEOUT, "Tool execution timed out.")
        except AuditError:
            raise
        except Exception:
            # Exceptions and invalid adapter outputs must not leak into model messages.
            result = _failure(ErrorCode.INTERNAL_ERROR, "Tool execution failed.")
        finally:
            self.audit.record(
                AuditEvent(
                    event="tool.finished",
                    session_id=context.session_id,
                    run_id=context.run_id,
                    operation_id=operation_id,
                    trace_id=context.trace_id,
                    span_id=span_id,
                    status=status,
                    duration_ms=max(0, int((monotonic() - started) * 1000)),
                    details={
                        **details,
                        "error_code": result.error.code.value if result.error else None,
                        "result_summary": {
                            "items": len(result.data),
                            "warnings": len(result.warnings),
                        },
                        "cache_hit": False,
                    },
                )
            )
        return ToolExecution(call.id, result)

    async def _dispatch(
        self,
        call: ToolCall,
        cancel: asyncio.Event | None,
        allow_dispatch: bool,
    ) -> tuple[ToolResult, TerminalStatus]:
        self._calls += 1
        if cancel is not None and cancel.is_set():
            return _failure(ErrorCode.CANCELLED, "Tool execution cancelled."), "cancelled"
        if not allow_dispatch or self._calls > self.max_calls or monotonic() >= self.deadline:
            return _failure(ErrorCode.BUDGET_EXCEEDED, "Tool budget exhausted."), "rejected"
        parsed = self.registry.parse_call(call.name, call.arguments)
        if isinstance(parsed, ToolResult):
            return parsed, "rejected"
        definition = self.registry.get(call.name)
        if definition is None or definition.handler is None:
            return _failure(ErrorCode.NOT_FOUND, "Tool is not available."), "rejected"
        normalized = json.dumps(parsed.model_dump(mode="json"), sort_keys=True, ensure_ascii=True)
        fingerprint = hashlib.sha256((call.name + normalized).encode()).hexdigest()
        if call.id in self._seen_ids or fingerprint in self._seen_arguments:
            return _failure(ErrorCode.DUPLICATE_CALL, "Repeated tool call."), "rejected"
        self._seen_ids.add(call.id)
        self._seen_arguments.add(fingerprint)
        timeout = min(definition.timeout_s, self.deadline - monotonic())
        if timeout <= 0:
            return _failure(ErrorCode.BUDGET_EXCEEDED, "Tool budget exhausted."), "rejected"
        result = await self._wait_handler(definition, parsed, cancel, timeout)
        if result.error is not None and result.error.code == ErrorCode.CANCELLED:
            return result, "cancelled"
        return result, ("partial" if result.warnings else "success") if result.ok else "error"

    async def _wait_handler(
        self,
        definition: ToolDefinition,
        arguments: Contract,
        cancel: asyncio.Event | None,
        timeout: float,
    ) -> ToolResult:
        async def invoke() -> ToolResult:
            async with self._lock:
                if cancel is not None and cancel.is_set():
                    return _failure(ErrorCode.CANCELLED, "Tool execution cancelled.")
                if monotonic() >= self.deadline:
                    raise TimeoutError
                result = await definition.handler(arguments)
                if not isinstance(result, ToolResult):
                    raise TypeError("Expected ToolResult.")
                raw = result.model_dump_json()
                if len(raw.encode("utf-8")) > self.max_output_bytes:
                    raise ValueError("Tool result exceeds size limit.")
                # Revalidate even if an adapter used model_construct or mutated a result.
                return ToolResult.model_validate_json(raw)

        work = asyncio.create_task(invoke())
        stop = asyncio.create_task(cancel.wait()) if cancel is not None else None
        tasks = [work, stop] if stop is not None else [work]
        try:
            done, _ = await asyncio.wait(
                tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if stop is not None and stop in done:
                return _failure(ErrorCode.CANCELLED, "Tool execution cancelled.")
            if work not in done:
                raise TimeoutError
            return await work
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
