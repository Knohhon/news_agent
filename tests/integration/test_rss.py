import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from news_assistant.agent.loop import NewsAgent
from news_assistant.bootstrap import main
from news_assistant.config import ConfigError, LLMSettings
from news_assistant.news.sources import SourceRegistry
from news_assistant.providers import rss
from news_assistant.providers.gateway import ModelReply
from news_assistant.providers.public_http import DownloadError, download, public_url
from news_assistant.providers.rss import Feed, RSSProvider, load_feeds, parse_feed
from news_assistant.telemetry.audit import AuditJournal
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import ErrorCode, SearchRSSArgs
from news_assistant.tools.executor import ToolCall
from news_assistant.tools.rss import rss_tools

BODY = (Path(__file__).parents[1] / "fixtures/rss.xml").read_bytes()
FEED = Feed(id="one", url="https://news.test/feed", publisher="Test")
ARGS = SearchRSSArgs(
    since=datetime(2026, 11, 1, tzinfo=UTC), until=datetime(2026, 11, 2, tzinfo=UTC)
)


@pytest.fixture
def provider(monkeypatch):
    async def fetch(url, **kwargs):
        if url != FEED.url:
            raise DownloadError(ErrorCode.TIMEOUT)
        return BODY, httpx.Headers(), url

    monkeypatch.setattr(rss, "download", fetch)
    second = Feed(id="two", url="https://other.test/feed", publisher="B")
    return RSSProvider([FEED, second])


def search(provider, sources=None, **args):
    tool = rss_tools(provider, sources or SourceRegistry()).get("search_rss")
    return asyncio.run(tool.handler(ARGS.model_copy(update=args)))


def test_period_sort_plain_text_and_partial_failure(provider):
    result = search(provider)
    assert [item["title"] for item in result.data] == ["Later", "Старт", "Unknown"]
    first, second, unknown = result.data
    assert first["url"] == "https://news.test/later"
    assert second["url"] == "https://news.test/a?id=1"
    assert second["snippet"] == "Наука и техника"
    assert second["published_at"] == "2026-11-01T00:00:00Z"
    assert unknown["date_confidence"] == "unknown" and unknown["published_at"] is None
    assert "two: TIMEOUT" in result.warnings and len(result.warnings) == 2


def test_query_limit_and_source_scope(provider):
    sources = SourceRegistry()
    assert search(provider, limit=1).data[0]["title"] == "Later"
    result = search(provider, sources, query="НАУКА", feed_ids=["one"])
    assert not result.warnings
    source_id = result.data[0]["source_id"]
    assert sources.resolve(source_id).title == "Старт"
    assert search(provider, sources, query="Старт").data[0]["source_id"] == source_id
    assert SourceRegistry().resolve(source_id) is None
    assert search(provider, query="Старт").data[0]["source_id"] != source_id


def test_invalid_selection_before_fetch(provider):
    assert search(provider, feed_ids=["one", "unknown"]).error.code == ErrorCode.INVALID_ARGUMENTS
    assert search(provider, feed_ids=[]).error.code == ErrorCode.INVALID_ARGUMENTS
    assert not provider._cache
    assert search(provider, feed_ids=["two"]).error.code == ErrorCode.TIMEOUT


def test_conditional_cache(monkeypatch):
    seen = []

    async def fetch(url, validators, **kwargs):
        seen.append(validators)
        return (
            (None if validators else BODY),
            httpx.Headers({"ETag": "abc", "Last-Modified": "date"}),
            url,
        )

    monkeypatch.setattr(rss, "download", fetch)
    provider = RSSProvider([FEED])
    first = search(provider, query="Старт")
    second = search(provider, query="Старт")
    assert seen == [{}, {"If-None-Match": "abc", "If-Modified-Since": "date"}]
    assert first.data[0]["retrieved_at"] == second.data[0]["retrieved_at"]


def test_atom_and_invalid_body():
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <title>Atom</title><link href="https://example.test/a"/>
    <updated>2026-11-01T08:00:00Z</updated></entry></feed>"""
    (item,) = parse_feed(atom, FEED, FEED.url, ARGS.until)
    assert item.date_confidence == "updated"
    with pytest.raises(DownloadError):
        parse_feed(b"not xml", FEED, FEED.url, ARGS.until)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://news.test",
        "https://user:pw@news.test/",
        "https://news.test:444",
        "http://127.0.0.1",
        "http://[::1]",
        "http://169.254.169.254",
        "http://localhost",
        "http://10.1.1.1",
        "http://[::ffff:127.0.0.1]",
        "http://224.0.0.1",
    ],
)
def test_blocked_url(url):
    with pytest.raises(DownloadError):
        public_url(url)


def test_config(tmp_path):
    path = tmp_path / "feeds.toml"
    row = '[[feeds]]\nid="one"\nurl="https://news.test/feed"\npublisher="Test"\n'
    path.write_text(row, encoding="utf-8")
    assert load_feeds(path) == [FEED]
    for invalid in [row * 2, "feeds = []", row.replace("news.test", "localhost")]:
        path.write_text(invalid, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_feeds(path)


@pytest.mark.parametrize("case", ["ok", "redirect", "mixed", "size", "mime", "encoding", "cancel"])
def test_transport(monkeypatch, case):
    seen = []

    async def addresses(self, host, *args, **kwargs):
        ips = ["1.1.1.1"]
        if host == "internal.test" or case == "mixed":
            ips.append("10.0.0.1")
        return [(None, None, None, None, (ip, 80)) for ip in ips]

    async def send(self, request):
        seen.append(request)
        assert request.url.host == "1.1.1.1"
        assert request.headers["Host"] == "news.test"
        assert request.extensions["sni_hostname"] == "news.test"
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://internal.test/feed"})
        if case == "cancel":
            raise asyncio.CancelledError
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html" if case == "mime" else "text/xml",
                "content-encoding": "br" if case == "encoding" else "identity",
            },
            stream=httpx.ByteStream(BODY),
        )

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", addresses)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    task = download(
        FEED.url, accepted={"text/xml"}, validators={}, max_bytes=1 if case == "size" else 4096
    )
    if case == "ok":
        assert asyncio.run(task)[0] == BODY
    else:
        with pytest.raises(asyncio.CancelledError if case == "cancel" else DownloadError):
            asyncio.run(task)
    assert len(seen) == (0 if case == "mixed" else 1)


def test_cli(provider, tmp_path, capsys):
    assert main(["--rss", "--data-dir", str(tmp_path)]) == 1
    assert "TIMEOUT" in capsys.readouterr().out
    events = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [e["event"] for e in events] == [
        "request.started",
        "tool.requested",
        "tool.finished",
        "request.finished",
    ]


def test_agent_rss_per_run(provider, tmp_path):
    ids = []

    class Model:
        async def complete(self, messages, tools, **kwargs):
            if messages[-1]["role"] == "user":
                assert tools[0]["function"]["name"] == "search_rss"
                return ModelReply(
                    tool_calls=[
                        ToolCall(id="rss", name="search_rss", arguments=ARGS.model_dump_json())
                    ]
                )
            ids.append(json.loads(messages[-1]["content"])["data"][0]["source_id"])
            return ModelReply(content="OK")

    with AuditJournal(tmp_path / "db", tmp_path / "log") as journal:
        agent = NewsAgent(
            LLMSettings(model="mock"),
            Model(),
            lambda sources: rss_tools(provider, sources),
            Telemetry(journal, None),
        )
        for _ in range(2):
            assert asyncio.run(agent.run("Новости")).output == "OK"
    assert ids[0] != ids[1]
