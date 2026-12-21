"""Request lifecycle independent of UI and future model/provider adapters."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter

from news_assistant.telemetry.audit import TerminalStatus
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.executor import ExecutionContext

_JSON = TypeAdapter(JsonValue)


@dataclass(frozen=True)
class RunContext:
    session_id: str
    run_id: str
    trace_id: str
    request_span_id: str

    def tool_context(self, llm_call_id: str, llm_span_id: str) -> ExecutionContext:
        return ExecutionContext(
            session_id=self.session_id,
            run_id=self.run_id,
            trace_id=self.trace_id,
            llm_call_id=llm_call_id,
            parent_span_id=llm_span_id,
        )


@dataclass(frozen=True)
class RunResult:
    context: RunContext
    output: JsonValue
    status: TerminalStatus


@dataclass(frozen=True)
class PartialResponse:
    content: str


class RequestRunner:
    def __init__(self, telemetry: Telemetry):
        self.telemetry = telemetry

    async def run(
        self,
        request: str,
        workflow: Callable[[RunContext], Awaitable[JsonValue | PartialResponse]],
        *,
        session_id: str | None = None,
    ) -> RunResult:
        session_id = session_id or uuid4().hex
        run_id, trace_id = uuid4().hex, uuid4().hex
        with self.telemetry.operation(
            "request",
            session_id=session_id,
            run_id=run_id,
            trace_id=trace_id,
            details={"input": request},
        ) as operation:
            context = RunContext(session_id, run_id, trace_id, operation.span_id)
            response = await workflow(context)
            if isinstance(response, PartialResponse):
                operation.status = "partial"
                response = response.content
            output = _JSON.validate_python(response, strict=True)
            json.dumps(output, allow_nan=False)
            operation.details["output"] = output
            return RunResult(context, output, operation.status)
