"""Exercise the agent loop with frozen provider replies and a local tool."""

from dataclasses import replace

from news_assistant.agent.loop import NewsAgent
from news_assistant.application.runner import RunResult
from news_assistant.config import LLMSettings
from news_assistant.providers.gateway import ModelReply
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import Contract, ToolResult
from news_assistant.tools.executor import ToolCall
from news_assistant.tools.registry import DEFAULT_TOOLS, ToolRegistry


class _ScriptedProvider:
    def __init__(self) -> None:
        self.replies = iter(
            (
                ModelReply(
                    tool_calls=[
                        ToolCall(
                            id="fixture-1", name="read_article", arguments='{"source_id":"src_1"}'
                        ),
                        ToolCall(
                            id="fixture-2", name="read_article", arguments='{"url":"blocked"}'
                        ),
                        ToolCall(
                            id="fixture-3", name="read_article", arguments='{"source_id":"src_2"}'
                        ),
                    ],
                    finish_reason="tool_calls",
                    input_tokens=10,
                    output_tokens=5,
                ),
                ModelReply(content="Bootstrap smoke completed.", input_tokens=20, output_tokens=8),
            )
        )

    async def complete(self, *, model, messages, tools, max_output_tokens) -> ModelReply:
        return next(self.replies)


async def run_smoke(telemetry: Telemetry) -> RunResult:
    async def read_fixture(args: Contract) -> ToolResult:
        return ToolResult(ok=True, data=[{"title": "Frozen bootstrap news", "source_id": "src_1"}])

    registry = ToolRegistry(
        tuple(
            replace(definition, handler=read_fixture)
            if definition.name == "read_article"
            else definition
            for definition in DEFAULT_TOOLS
        )
    )

    agent = NewsAgent(LLMSettings(model="mock-bootstrap"), _ScriptedProvider(), registry, telemetry)
    return await agent.run("Synthetic bootstrap request.")
