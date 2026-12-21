import asyncio
import json
from dataclasses import replace

import pytest

from news_assistant.agent.loop import NewsAgent
from news_assistant.config import LLMSettings
from news_assistant.providers.gateway import ModelReply
from news_assistant.telemetry.audit import AuditJournal
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import ToolResult
from news_assistant.tools.executor import ToolCall
from news_assistant.tools.registry import DEFAULT_TOOLS, ToolRegistry


def calls(*ids, **usage):
    return ModelReply(
        tool_calls=[
            ToolCall(id=i, name="read_article", arguments=json.dumps({"source_id": i})) for i in ids
        ],
        finish_reason="tool_calls",
        **usage,
    )


class Scenario:
    def __init__(self, journal):
        self.journal = journal
        self.requests = []
        self.read = []
        self.replies = []

    async def complete(self, **kwargs):
        self.requests.append(kwargs)
        return self.replies.pop(0)

    async def article(self, args):
        self.read.append(args.source_id)
        return ToolResult(ok=True, data=[{"source_id": args.source_id}])

    def agent(self, **limits):
        tool = next(t for t in DEFAULT_TOOLS if t.name == "read_article")
        return NewsAgent(
            LLMSettings(model="mock", **limits),
            self,
            ToolRegistry((replace(tool, handler=self.article),)),
            Telemetry(self.journal, None),
        )

    def run(self, *replies, **limits):
        self.replies = list(replies)
        return asyncio.run(self.agent(**limits).run("Новости"))

    def finished(self):
        events = map(json.loads, self.journal.log_path.read_text(encoding="utf-8").splitlines())
        return [e for e in events if e["event"].endswith(".finished")]


@pytest.fixture
def scenario(tmp_path):
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        yield Scenario(journal)


def test_batch_preserves_rejected_ids_and_reserves_final(scenario):
    result = scenario.run(calls("src_1", "src_2"), ModelReply(content="Ответ"), max_tool_calls=1)
    assert result.output == "Ответ"
    assert result.status == "success"
    assert scenario.read == ["src_1"]
    first, final = scenario.requests
    assert len(first["messages"]) == 2
    assert len(first["tools"]) == 1
    assert final["tools"] == []
    assistant, one, two = final["messages"][2:]
    assert [c["id"] for c in assistant["tool_calls"]] == ["src_1", "src_2"]
    assert [one["tool_call_id"], two["tool_call_id"]] == ["src_1", "src_2"]
    assert json.loads(two["content"])["error"]["code"] == "BUDGET_EXCEEDED"


def test_final_tool_attempt_audited_without_dispatch(scenario):
    result = scenario.run(calls("src_1"), calls("src_2"), max_rounds=1)
    assert scenario.read == ["src_1"]
    assert scenario.requests[-1]["tools"] == []
    assert result.status == "partial"
    assert [e["status"] for e in scenario.finished()] == [
        "success",
        "success",
        "success",
        "rejected",
        "partial",
    ]


def test_repeated_call_then_success(scenario):
    result = scenario.run(calls("src_1"), calls("src_1"), ModelReply(content="Ответ"))
    assert result.status == "success"
    assert scenario.read == ["src_1"]
    assert len(scenario.requests) == 3
    assert "DUPLICATE_CALL" in scenario.requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("limits", [{"max_tokens_per_run": 10}, {"context_tokens": 10}])
def test_insufficient_budget_blocks_first_call(scenario, limits):
    assert scenario.run(**limits).status == "partial"
    assert scenario.requests == []


def test_usage_overrun_blocks_handler(scenario):
    result = scenario.run(calls("src_1", input_tokens=100_001))
    assert result.status == "partial"
    assert scenario.read == []
    assert scenario.finished()[-2]["status"] == "rejected"


def test_token_reserve_forces_final_without_tools(scenario):
    result = scenario.run(
        calls("src_1", input_tokens=8000, output_tokens=10),
        ModelReply(content="Ответ"),
        max_tokens_per_run=10_000,
        max_output_tokens=256,
    )
    assert result.status == "success"
    assert scenario.requests[-1]["tools"] == []
    assert scenario.requests[-1]["max_output_tokens"] == 256


def test_no_source_does_not_publish_model_claim(scenario):
    result = scenario.run(ModelReply(content="unverified"))
    assert result.status == "partial"
    assert "unverified" not in result.output


def test_event_cancel_during_generation(scenario):
    async def run():
        cancel = asyncio.Event()

        async def blocked(**kwargs):
            cancel.set()
            await asyncio.Event().wait()

        scenario.complete = blocked
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(scenario.agent().run("Новости", cancel=cancel), 2)

    asyncio.run(run())
    assert [e["status"] for e in scenario.finished()] == ["cancelled", "cancelled"]


def test_model_timeout_returns_partial(scenario):
    async def blocked(**kwargs):
        await asyncio.Event().wait()

    scenario.complete = blocked
    result = scenario.run(deadline_s=1)
    assert result.status == "partial"
    assert [e["status"] for e in scenario.finished()] == ["cancelled", "partial"]


def test_cancel_before_start_still_audits_request(scenario):
    cancel = asyncio.Event()
    cancel.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario.agent().run("Новости", cancel=cancel))
    assert scenario.requests == []
    assert [e["status"] for e in scenario.finished()] == ["cancelled"]


def test_new_run_resets_tool_budget_and_history(scenario):
    agent = scenario.agent(max_tool_calls=1)
    scenario.replies = [calls("src_1"), ModelReply(content="Ответ")] * 2

    async def run():
        for request in ("Первый", "Второй"):
            result = await agent.run(request)
            assert result.status == "success"

    asyncio.run(run())
    assert scenario.read == ["src_1", "src_1"]
    assert len(scenario.requests[2]["messages"]) == 2
