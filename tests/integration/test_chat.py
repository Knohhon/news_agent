import asyncio
import json

import httpx
import pytest

from news_assistant.bootstrap import main
from news_assistant.providers.chat import ChatProvider
from news_assistant.providers.gateway import ModelProviderError

_KEY = "private-fixture-key"
_BASE = "https://provider.test/v1"
_CALL = {"type": "function", "id": "call-1", "function": {"name": "get_code", "arguments": "{}"}}


def completion(content=None, calls=None):
    return {
        "choices": [
            {
                "finish_reason": "tool_calls" if calls else "stop",
                "message": {"role": "assistant", "content": content, "tool_calls": calls},
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }


def send(handler):
    provider = ChatProvider(_BASE, _KEY, transport=httpx.MockTransport(handler))
    return asyncio.run(provider.complete(model="test", messages=[], tools=[]))


def test_usage_and_arguments_are_preserved():
    call = {**_CALL, "function": {"name": "get_code", "arguments": "{broken"}}
    reply = send(lambda _: httpx.Response(200, json=completion(calls=[call])))
    assert reply.as_message()["tool_calls"] == [call]
    assert (reply.input_tokens, reply.output_tokens) == (12, 8)


@pytest.mark.parametrize(
    "body",
    [
        b"invalid",
        b"x" * 524289,
        b'{"choices":[]}',
        json.dumps(completion(calls=[_CALL, _CALL])).encode(),
        json.dumps(completion(calls=[{**_CALL, "type": "unknown"}])).encode(),
        json.dumps(completion(calls=[{**_CALL, "id": _KEY, "function": {}}])).encode(),
    ],
)
def test_bad_response_does_not_expose_details(body):
    with pytest.raises(ModelProviderError) as error:
        send(lambda _: httpx.Response(200, content=body))
    assert _KEY not in str(error.value)


@pytest.mark.parametrize("status", [302, 401, 429, 503])
def test_no_redirect_or_implicit_retry(status):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, headers={"Location": "https://other.test"}, text=_KEY)

    with pytest.raises(ModelProviderError, match=f"^HTTP {status}$"):
        send(handler)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "exc,expected",
    [
        (httpx.ReadTimeout, TimeoutError),
        (httpx.ConnectError, ModelProviderError),
        (asyncio.CancelledError, asyncio.CancelledError),
    ],
)
def test_transport_errors(exc, expected):
    def handler(request):
        raise exc(_KEY)

    with pytest.raises(expected) as error:
        send(handler)
    if expected is not asyncio.CancelledError:
        assert _KEY not in str(error.value)


@pytest.mark.parametrize(
    "base",
    [
        "http://example.test",
        "https://user:pass@example.test",
        "https://example.test?q=key",
        "ftp://localhost",
        "/relative",
    ],
)
def test_endpoint_rejected(base):
    with pytest.raises(ValueError):
        ChatProvider(base, _KEY)


def test_cli_probe(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", _KEY)
    seen = []

    async def respond(self, request):
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {_KEY}"
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "fixture"
        assert body["max_completion_tokens"] == 128
        if len(seen) == 1:
            assert body["tool_choice"] == "auto"
            assert body["tools"][0]["function"]["name"] == "get_code"
            return httpx.Response(200, json=completion(calls=[_CALL]))
        assert "tools" not in body and "tool_choice" not in body
        _, assistant, tool = body["messages"]
        assert assistant["tool_calls"] == [_CALL]
        assert tool["tool_call_id"] == "call-1"
        code = json.loads(tool["content"])["data"][0]["code"]
        return httpx.Response(200, json=completion(code))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    assert main(["--check-model", "--model", "fixture", "--data-dir", str(tmp_path)]) == 0
    assert len(seen) == 2
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert _KEY not in raw + capsys.readouterr().out
    events = [json.loads(line) for line in raw.splitlines()]
    assert [event["event"] for event in events] == [
        "request.started",
        "llm.started",
        "llm.finished",
        "tool.requested",
        "tool.finished",
        "llm.started",
        "llm.finished",
        "request.finished",
    ]


def test_custom_endpoint_does_not_use_openai_key(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", _KEY)
    monkeypatch.delenv("NEWS_ASSISTANT_LLM_KEY", raising=False)
    config = tmp_path / "llm.toml"
    config.write_text('[llm]\nmodel="test"\nbase_url="http://127.0.0.1:8080/v1"', encoding="utf-8")
    assert main(["--check-model", "--config", str(config), "--data-dir", str(tmp_path)]) == 2
    assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize(
    "answers", [[completion(_KEY)], [completion(calls=[_CALL]), completion("wrong")]]
)
def test_probe_fails_closed(monkeypatch, tmp_path, capsys, answers):
    monkeypatch.setenv("OPENAI_API_KEY", _KEY)

    async def respond(self, request):
        return httpx.Response(200, json=answers.pop(0))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    assert main(["--check-model", "--model", "test", "--data-dir", str(tmp_path)]) == 1
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert _KEY not in raw + capsys.readouterr().out
    assert json.loads(raw.splitlines()[-1])["status"] == "error"


def test_probe_respects_budget_before_http(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", _KEY)
    config = tmp_path / "model.toml"
    config.write_text('[llm]\nmodel="test"\nmax_tokens_per_run=1', encoding="utf-8")

    async def unexpected(self, request):
        pytest.fail("No network calls when budget is insufficient")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    assert main(["--check-model", "--config", str(config), "--data-dir", str(tmp_path)]) == 1
    assert "llm.started" not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
