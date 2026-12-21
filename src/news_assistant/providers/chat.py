"""Non-streaming Chat Completions adapter. One HTTP attempt per gateway call."""

import os
from typing import Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from news_assistant.config import ConfigError, LLMSettings
from news_assistant.providers.gateway import ModelProviderError, ModelReply
from news_assistant.tools.executor import ToolCall

_MAX_BYTES = 512 * 1024


class _WireModel(BaseModel):
    # Accept provider metadata but never forward it into the agent or audit.
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class _Function(_WireModel):
    name: str
    arguments: str


class _Call(_WireModel):
    id: str
    type: Literal["function"]
    function: _Function


class _Message(_WireModel):
    role: Literal["assistant"]
    content: str | None = None
    tool_calls: list[_Call] | None = None


class _Choice(_WireModel):
    message: _Message
    finish_reason: Literal["stop", "tool_calls", "length", "content_filter"]


class _Usage(_WireModel):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class _Completion(_WireModel):
    choices: list[_Choice] = Field(min_length=1, max_length=1)
    usage: _Usage | None = None

    def reply(self) -> ModelReply:
        choice = self.choices[0]
        calls = choice.message.tool_calls or []
        if bool(calls) != (choice.finish_reason == "tool_calls"):
            raise ValueError("Inconsistent tool turn.")
        if len({call.id for call in calls}) != len(calls):
            raise ValueError("Ambiguous call IDs.")
        return ModelReply(
            content=choice.message.content or "",
            tool_calls=[
                ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments)
                for c in calls
            ],
            finish_reason=choice.finish_reason,
            input_tokens=self.usage.prompt_tokens if self.usage else 0,
            output_tokens=self.usage.completion_tokens if self.usage else 0,
        )


def endpoint(base_url: str) -> httpx.URL:
    try:
        url = httpx.URL(base_url.rstrip("/") + "/chat/completions")
    except httpx.InvalidURL:
        raise ValueError("Invalid LLM endpoint.") from None
    local = url.host in {"localhost", "127.0.0.1", "::1"}
    if (
        not url.host
        or url.userinfo
        or "?" in base_url
        or "#" in base_url
        or url.scheme not in ({"https", "http"} if local else {"https"})
    ):
        raise ValueError("Expected HTTPS or loopback HTTP without URL credentials or query.")
    return url


class ChatProvider:
    def __init__(
        self, base_url: str, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.url = endpoint(base_url)
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ValueError("Invalid LLM credential.")
        self._key = api_key
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: LLMSettings) -> tuple[Self, str]:
        name = (
            "OPENAI_API_KEY"
            if settings.base_url.rstrip("/") == "https://api.openai.com/v1"
            else "NEWS_ASSISTANT_LLM_KEY"
        )
        key = os.environ.get(name, "")
        if not settings.model.strip() or not key:
            raise ConfigError(f"Укажите модель и задайте {name}.")
        try:
            return cls(settings.base_url, key), key
        except ValueError:
            raise ConfigError("Проверьте адрес модели и формат ключа.") from None

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, JsonValue]],
        tools: list[dict[str, JsonValue]],
        max_output_tokens: int = 2048,
    ) -> ModelReply:
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "max_completion_tokens": max_output_tokens,
        }
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        try:
            async with (
                httpx.AsyncClient(
                    transport=self._transport, trust_env=False, follow_redirects=False, timeout=30
                ) as client,
                client.stream(
                    "POST",
                    self.url,
                    json=payload,
                    headers={"Authorization": f"Bearer {self._key}", "Accept-Encoding": "identity"},
                ) as response,
            ):
                if response.status_code != 200:
                    raise ModelProviderError(f"HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_BYTES:
                        raise ModelProviderError("Response too large.")
                    body.extend(chunk)
                return _Completion.model_validate_json(body).reply()
        except httpx.TimeoutException:
            raise TimeoutError("Model timeout.") from None
        except httpx.HTTPError:
            raise ModelProviderError("Model transport failed.") from None
        except (ValueError, RecursionError):
            raise ModelProviderError("Invalid model response.") from None
