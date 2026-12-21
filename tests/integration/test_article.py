import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from news_assistant.agent.loop import NewsAgent
from news_assistant.bootstrap import main
from news_assistant.config import LLMSettings
from news_assistant.news.sources import Publication, SourceRegistry
from news_assistant.providers import article, rss
from news_assistant.providers.gateway import ModelReply
from news_assistant.providers.rss import Feed, RSSProvider
from news_assistant.providers.tavily import TavilyProvider
from news_assistant.telemetry.audit import AuditJournal
from news_assistant.telemetry.exporter import MemoryExporter, RemoteDelivery
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.article import article_definition
from news_assistant.tools.contracts import ErrorCode, ReadArticleArgs
from news_assistant.tools.executor import ToolCall
from news_assistant.tools.search import search_tools

FIXTURES = Path(__file__).parents[1] / "fixtures"
HTML = (FIXTURES / "article.html").read_bytes()
MARKER = "Тестовая обсерватория"
SOURCE = Publication(
    url="https://news.test/item",
    publisher="Test",
    source_type="web",
    title="Title",
    retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
    snippet="Excerpt",
    published_at=None,
    date_confidence="unknown",
)


def read(source=SOURCE):
    sources = SourceRegistry()
    args = ReadArticleArgs(source_id=sources.register(source))
    return asyncio.run(article_definition(sources).handler(args))


@pytest.fixture
def downloads(monkeypatch):
    seen = []

    async def fetch(url, *, accepted, validators):
        seen.append(url)
        assert "text/html" in accepted and not validators
        return HTML, httpx.Headers(), url

    monkeypatch.setattr(article, "download", fetch)
    return seen


def test_extract_plain_text(downloads):
    result = read()
    assert result.ok and not result.warnings
    (item,) = result.data
    assert downloads == [SOURCE.url]
    assert item["extraction_status"] == "extracted"
    assert item["url"] == SOURCE.url
    assert MARKER in item["article_text"]
    for forbidden in ("marker", "Меню сайта", "<p>"):
        assert forbidden not in item["article_text"]


def test_foreign_id_and_arbitrary_url_blocked(downloads):
    other = SourceRegistry().register(SOURCE)
    for value in (other, SOURCE.url):
        result = asyncio.run(
            article_definition(SourceRegistry()).handler(ReadArticleArgs(source_id=value))
        )
        assert result.error.code == ErrorCode.NOT_FOUND
    assert downloads == []


def test_truncated(downloads, monkeypatch):
    monkeypatch.setattr(article, "_extract", lambda _: "я" * 7000)
    result = read()
    assert result.warnings
    assert result.data[0]["extraction_status"] == "truncated"
    assert len(result.data[0]["article_text"]) == 6000


def test_parser_failure_is_safe(downloads, monkeypatch):
    def fail(_):
        raise ValueError("private diagnostic")

    monkeypatch.setattr(article, "_extract", fail)
    result = read()
    assert result.error.code == ErrorCode.EXTRACTION_FAILED
    assert "private" not in result.model_dump_json()


def test_cancel_propagates(monkeypatch):
    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(article, "download", cancel)
    with pytest.raises(asyncio.CancelledError):
        read()


@pytest.mark.parametrize(
    "status,mime,code",
    [
        (302, "text/html", ErrorCode.BLOCKED_URL),
        (403, "text/html", ErrorCode.AUTH_REQUIRED),
        (404, "text/html", ErrorCode.NOT_FOUND),
        (200, "application/pdf", ErrorCode.EXTRACTION_FAILED),
        (200, "text/html", ErrorCode.EXTRACTION_FAILED),
    ],
)
def test_article_http_boundaries(monkeypatch, status, mime, code):
    calls = []

    async def send(self, request):
        calls.append(request)
        return httpx.Response(
            status,
            headers={"Location": "http://127.0.0.1/", "Content-Type": mime},
            content=b"<html><body></body></html>",
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    result = read(SOURCE.model_copy(update={"url": "https://1.1.1.1/item"}))
    assert result.error.code == code
    assert len(calls) == 1


@pytest.mark.parametrize(
    "args", [["--read", "1"], ["--rss", "--read", "0"], ["--rss", "--read", "21"]]
)
def test_invalid_cli_selection(args):
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_cli_read_and_audit(downloads, monkeypatch, tmp_path, capsys):
    async def feed(url, **kwargs):
        return (FIXTURES / "rss.xml").read_bytes(), httpx.Headers(), url

    monkeypatch.setattr(rss, "download", feed)
    args = ["--rss", "--query", "Unknown", "--data-dir", str(tmp_path), "--read"]
    assert main([*args, "2"]) == 1
    assert not downloads
    capsys.readouterr()
    assert main([*args, "1"]) == 0
    assert downloads == ["https://news.test/unknown"]
    result = json.loads(capsys.readouterr().out)
    assert MARKER in result["data"][0]["article_text"]
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert MARKER not in raw
    events = [json.loads(line) for line in raw.splitlines()][-6:]
    assert len({event["run_id"] for event in events}) == 1
    assert [
        event["details"]["tool_name"] for event in events if event["event"] == "tool.requested"
    ] == ["search_rss", "read_article"]


def test_agent_search_and_read_with_three_tools(downloads, tmp_path):
    class Model:
        async def complete(self, messages, tools, **kwargs):
            assert len(tools) == 3
            last = messages[-1]
            if last["role"] == "user":
                call = ToolCall(
                    id="find",
                    name="search_web",
                    arguments=json.dumps(
                        {
                            "query": "science",
                            "since": "2026-11-01T00:00:00Z",
                            "until": "2026-11-02T00:00:00Z",
                        }
                    ),
                )
            elif last["tool_call_id"] == "find":
                source = json.loads(last["content"])["data"][0]
                call = ToolCall(
                    id="read",
                    name="read_article",
                    arguments=json.dumps({"source_id": source["source_id"]}),
                )
            else:
                assert MARKER in last["content"]
                return ModelReply(content="Ответ по данным статьи.")
            return ModelReply(tool_calls=[call], finish_reason="tool_calls")

    web = TavilyProvider(
        "fixture-key",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=(FIXTURES / "tavily.json").read_bytes())
        ),
    )
    feed = RSSProvider([Feed(id="test", url="https://news.test/feed", publisher="Test")])
    exporter = MemoryExporter()
    with AuditJournal(tmp_path / "audit.sqlite3", tmp_path / "audit.jsonl") as journal:
        telemetry = Telemetry(journal, RemoteDelivery(exporter), capture_content=True)
        agent = NewsAgent(
            LLMSettings(model="mock"),
            Model(),
            lambda sources: search_tools(sources, rss=feed, web=web),
            telemetry,
        )
        try:
            result = asyncio.run(agent.run("Новости"))
        finally:
            assert telemetry.close()
    assert result.status == "success"
    assert downloads == ["https://news.test/a?id=1"]
    assert len(exporter.observations) == 6
    assert MARKER not in repr(exporter.observations)
    assert MARKER not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert MARKER.encode() not in (tmp_path / "audit.sqlite3").read_bytes()
