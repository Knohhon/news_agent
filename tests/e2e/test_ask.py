"""Run the developer CLI across the real gateway, loop, registry, executor and audit."""

import json
from pathlib import Path

import httpx
import pytest

from news_assistant.application import ask
from news_assistant.bootstrap import main
from news_assistant.providers import article, rss
from news_assistant.telemetry.exporter import MemoryExporter

FIXTURES = Path(__file__).parents[1] / "fixtures"
QUESTION = "Что нового в науке?"
KEY = "fake-model-credential"


class Scenario:
    def __init__(self, tmp_path):
        self.directory = tmp_path
        self.requests = []
        self.exporter = MemoryExporter()
        self.answer = None
        self.summary = "Наблюдения завершены."
        self.supported = True
        self.web = False
        self.feed_path = tmp_path / "feeds.toml"
        self.feed_path.write_text(
            '[[feeds]]\nid="one"\npublisher="Fixture"\nurl="https://news.test/feed"\n',
            encoding="utf-8",
        )

    def run(self, *extra):
        return main(
            [
                "--ask",
                QUESTION,
                "--model",
                "mock",
                "--data-dir",
                str(self.directory),
                "--feeds",
                str(self.feed_path),
                *extra,
            ]
        )

    def events(self):
        return [
            json.loads(row)
            for row in (self.directory / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]

    def respond(self, request):
        self.requests.append(request)
        if request.url.host == "api.tavily.com":
            assert self.web and request.headers["authorization"] == "Bearer fake-search-key"
            return httpx.Response(200, content=(FIXTURES / "tavily.json").read_bytes())
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        payload = json.loads(request.content)
        last = payload["messages"][-1]
        tools = {t["function"]["name"] for t in payload.get("tools", [])}
        message = {"role": "assistant"}

        def call(name, args):
            message["tool_calls"] = [
                {
                    "type": "function",
                    "id": name,
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]

        if not self.supported:
            message["content"] = "Unsupported"
        elif "get_code" in tools:
            call("get_code", {})
        elif last.get("tool_call_id") == "get_code":
            message["content"] = json.loads(last["content"])["data"][0]["code"]
        elif last["role"] == "user":
            assert last["content"] == QUESTION
            assert "source_ids" in payload["messages"][0]["content"]
            assert tools == (
                {"search_rss", "read_article"} | ({"search_web"} if self.web else set())
            )
            call(
                "search_web" if self.web else "search_rss",
                {
                    "since": "2026-11-01T00:00:00Z",
                    "until": "2026-11-02T00:00:00Z",
                    "query": "Наука",
                },
            )
        else:
            item = json.loads(last["content"])["data"][0]
            if last["tool_call_id"] != "read_article":
                call("read_article", {"source_id": item["source_id"]})
            else:
                assert "Тестовая обсерватория" in item["article_text"]
                message["content"] = self.answer or json.dumps(
                    {"items": [{"summary": self.summary, "source_ids": [item["source_id"]]}]}
                )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": message,
                        "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30},
            },
        )


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    instance = Scenario(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("TAVILY_API_KEY", "fake-search-key")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "fake-public-key")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fake-secret-key")
    monkeypatch.setattr(ask, "LangfuseExporter", lambda _: instance.exporter)

    async def send(self, request):
        return instance.respond(request)

    async def feed(url, **kwargs):
        assert url == "https://news.test/feed"
        return (FIXTURES / "rss.xml").read_bytes(), httpx.Headers(), url

    async def page(url, **kwargs):
        assert url == "https://news.test/a?id=1"
        return (FIXTURES / "article.html").read_bytes(), httpx.Headers(), url

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(rss, "download", feed)
    monkeypatch.setattr(article, "download", page)
    return instance


@pytest.mark.parametrize("web", [False, True])
def test_ask_with_cited_answer(scenario, web, capsys):
    scenario.web = web
    assert scenario.run(*(["--with-web"] if web else [])) == 0
    out = capsys.readouterr()
    assert "Наблюдения завершены." in out.out
    assert "https://news.test/a?id=1" in out.out
    assert ("не подтверждена" in out.out) == web
    events = scenario.events()
    roots = [e for e in events if e["event"] == "request.finished"]
    assert len(roots) == 2
    run = roots[-1]
    assert run["status"] == "success"
    assert run["run_id"] in out.err and run["trace_id"] in out.err
    spans = [o for o in scenario.exporter.observations if o.trace_id == run["trace_id"]]
    assert len(spans) == 6
    assert all(o.content is None for o in spans)
    assert {o.metadata["tool_name"] for o in spans if o.kind == "tool"} == {
        "search_web" if web else "search_rss",
        "read_article",
    }
    assert KEY not in str(events) + str(out)
    assert "Тестовая обсерватория" not in str(events)


@pytest.mark.parametrize(
    "answer",
    [
        "unverified",
        '{"items":[{"summary":"unverified","source_ids":["src_fake"]}]}',
        '{"items":[{"summary":"unverified","source_ids":[]}]}',
    ],
)
def test_invalid_answer_is_not_published(scenario, answer, capsys):
    scenario.answer = answer
    assert scenario.run() == 1
    assert "unverified" not in capsys.readouterr().out
    assert scenario.events()[-1]["status"] == "partial"


def test_failed_capability_blocks_agent(scenario):
    scenario.supported = False
    assert scenario.run() == 1
    assert len(scenario.requests) == 1
    assert all(QUESTION not in r.content.decode() for r in scenario.requests)
    assert scenario.events()[-1]["status"] == "error"


@pytest.mark.parametrize("key", ["OPENAI_API_KEY", "LANGFUSE_SECRET_KEY", "TAVILY_API_KEY"])
def test_missing_config_blocks_external_calls(scenario, key, monkeypatch):
    monkeypatch.delenv(key)
    assert scenario.run("--with-web") == 2
    assert not scenario.requests


def test_local_keys_never_sent_to_other_endpoint(scenario):
    config = scenario.directory / "custom.toml"
    config.write_text('[telemetry]\nlangfuse_base_url="https://other.test"', encoding="utf-8")
    assert scenario.run("--local-langfuse", "--config", str(config)) == 2
    assert not scenario.requests


def test_export_failure_keeps_answer(scenario, monkeypatch, capsys):
    def fail(_):
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(scenario.exporter, "export", fail)
    assert scenario.run() == 0
    output = capsys.readouterr()
    assert "degraded" in output.err and "Наблюдения" in output.out
    assert any(e["event"] == "telemetry.export_error" for e in scenario.events())
    assert "private diagnostic" not in str(output) + str(scenario.events())


def test_untrusted_link_with_valid_id_is_rejected(scenario, capsys):
    scenario.summary = "https://fake.test/"
    assert scenario.run() == 1
    assert "fake.test" not in capsys.readouterr().out


def test_audit_failure_prevents_probe(scenario, tmp_path, capsys):
    (tmp_path / "audit.sqlite3").mkdir()
    assert scenario.run() == 1
    assert not scenario.requests
    assert "аудита" in capsys.readouterr().err
