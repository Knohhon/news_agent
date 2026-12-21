import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from news_assistant.bootstrap import main
from news_assistant.news.sources import SourceRegistry
from news_assistant.providers.rss import Feed, RSSProvider, parse_feed
from news_assistant.providers.tavily import TavilyProvider
from news_assistant.tools.contracts import ErrorCode, SearchRSSArgs, SearchWebArgs
from news_assistant.tools.search import search_tools

KEY = "fixture-credential"
FIXTURES = Path(__file__).parents[1] / "fixtures"
ARGS = SearchWebArgs(
    query="Наука",
    since=datetime(2026, 11, 1, tzinfo=UTC),
    until=datetime(2026, 11, 2, tzinfo=UTC),
    limit=7,
)


def response():
    return httpx.Response(
        200,
        content=(FIXTURES / "tavily.json").read_bytes(),
        headers={"Content-Type": "application/json"},
    )


def execute(handler, args=ARGS):
    provider = TavilyProvider(KEY, transport=httpx.MockTransport(handler))
    tool = search_tools(SourceRegistry(), web=provider).get("search_web")
    return asyncio.run(tool.handler(args))


def test_web_request_and_postfilter():
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert json.loads(request.content) == {
            "query": "Наука",
            "topic": "news",
            "search_depth": "basic",
            "max_results": 7,
            "include_answer": False,
            "include_raw_content": False,
            "include_published_date": True,
            "start_date": "2026-10-31",
            "end_date": "2026-11-02",
        }
        return response()

    result = execute(handle)
    assert result.ok and len(result.warnings) == 2
    first, second = result.data
    assert first["title"] == "Старт" and first["snippet"] == "Наука & техника"
    assert first["url"] == "https://news.test/a?id=1"
    assert first["source_type"] == "web" and first["publisher"] == "news.test"
    assert first["published_at"] == "2026-11-01T00:00:00Z"
    assert first["date_confidence"] == "estimated"
    assert second["date_confidence"] == "unknown" and second["published_at"] is None
    assert "Ignored" not in result.model_dump_json()


def test_shared_rss_web_registry(monkeypatch):
    feed = Feed(id="one", url="https://news.test/feed", publisher="Test")
    rss = RSSProvider([feed])

    async def read(_):
        return parse_feed((FIXTURES / "rss.xml").read_bytes(), feed, feed.url, ARGS.until)

    monkeypatch.setattr(rss, "read", read)
    sources = SourceRegistry()
    assert search_tools(sources, rss=rss).get("search_web") is None
    web = TavilyProvider(KEY, transport=httpx.MockTransport(lambda request: response()))
    tools = search_tools(sources, rss=rss, web=web)
    assert {item["function"]["name"] for item in tools.available_schemas()} == {
        "search_rss",
        "search_web",
        "read_article",
    }
    rss_args = SearchRSSArgs(**ARGS.model_dump())
    rss_item = asyncio.run(tools.get("search_rss").handler(rss_args)).data[0]
    web_item = asyncio.run(tools.get("search_web").handler(ARGS)).data[0]
    assert web_item["source_id"] == rss_item["source_id"]
    assert sources.resolve(web_item["source_id"]).source_type == "rss"


@pytest.mark.parametrize(
    "status,code",
    [
        (400, ErrorCode.INVALID_ARGUMENTS),
        (401, ErrorCode.AUTH_REQUIRED),
        (403, ErrorCode.AUTH_REQUIRED),
        (429, ErrorCode.RATE_LIMITED),
        (503, ErrorCode.NETWORK_ERROR),
        (307, ErrorCode.NETWORK_ERROR),
    ],
)
def test_http_error_no_retry_or_redirect(status, code):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://other.test/"}, text=KEY)

    result = execute(handler)
    assert result.error.code == code and len(calls) == 1
    assert KEY not in result.model_dump_json()


@pytest.mark.parametrize(
    "error,code",
    [(httpx.ReadTimeout, ErrorCode.TIMEOUT), (httpx.ConnectError, ErrorCode.NETWORK_ERROR)],
)
def test_network_error(error, code):
    def handler(request):
        raise error(KEY)

    result = execute(handler)
    assert result.error.code == code and KEY not in result.model_dump_json()


def test_cancel_propagates():
    async def stop(request):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        execute(stop)


@pytest.mark.parametrize("raw", [b"bad json", b"{}", b'{"results":[{}]}', b"x" * 524289])
def test_bad_response(raw):
    assert (
        execute(lambda _: httpx.Response(200, content=raw)).error.code
        == ErrorCode.EXTRACTION_FAILED
    )


@pytest.mark.parametrize(
    "query", ["  ", KEY, "Bearer private", "tvly-unknown-credential", "C:\\private\\news.txt"]
)
def test_query_blocked_before_http(query):
    args = ARGS.model_copy(update={"query": query})
    result = execute(lambda _: pytest.fail("Unexpected HTTP call"), args)
    assert result.error.code == ErrorCode.INVALID_ARGUMENTS


def test_cli_no_key(monkeypatch, tmp_path):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    assert main(["--web", "--query", "test", "--data-dir", str(tmp_path)]) == 2
    assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize("status", [200, 401])
def test_cli_audit_and_redaction(monkeypatch, tmp_path, capsys, status):
    monkeypatch.setenv("TAVILY_API_KEY", KEY)

    async def respond(self, request):
        if status == 401:
            return httpx.Response(status, text=f"private-body {KEY}")
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": "https://news.test/a", "title": "Example"},
                    {"url": "https://news.test/b", "title": KEY},
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    assert main(["--web", "--query", "test", "--data-dir", str(tmp_path)]) == (
        0 if status == 200 else 1
    )
    output = capsys.readouterr().out
    log = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert KEY not in log + output and "private-body" not in log + output
    assert KEY.encode() not in (tmp_path / "audit.sqlite3").read_bytes()
    events = [json.loads(line) for line in log.splitlines()]
    assert [e["event"] for e in events] == [
        "request.started",
        "tool.requested",
        "tool.finished",
        "request.finished",
    ]
    if status == 200:
        assert json.loads(output)["data"][0]["title"] == "Example"
    else:
        assert events[-1]["status"] == "error" and "AUTH_REQUIRED" in output


def test_partial_day_end_and_result_limit():
    args = ARGS.model_copy(update={"until": datetime(2026, 11, 1, 16, tzinfo=UTC), "limit": 1})

    def handle(request):
        body = json.loads(request.content)
        assert body["end_date"] == "2026-11-02" and body["max_results"] == 1
        return response()

    assert len(execute(handle, args).data) == 1


def test_empty_results_are_success():
    result = execute(lambda _: httpx.Response(200, json={"results": []}))
    assert result.ok and not result.data and not result.warnings
