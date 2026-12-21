"""One bounded Tavily news search, without provider-generated answers."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from news_assistant.news.sources import Publication
from news_assistant.providers.normalize import canonical_url, plain_text
from news_assistant.providers.public_http import DownloadError
from news_assistant.telemetry.redaction import Redactor
from news_assistant.tools.contracts import ErrorCode, SearchWebArgs


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    results: list[object] = Field(max_length=20)


class _Hit(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    url: str = Field(max_length=4096)
    title: str
    content: str | None = None
    published_date: str | None = None


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError, TypeError):
        pass
    return None


def _status(status: int) -> ErrorCode:
    if status in (401, 403):
        return ErrorCode.AUTH_REQUIRED
    if status in (429, 432, 433, 434):
        return ErrorCode.RATE_LIMITED
    if status in (400, 422):
        return ErrorCode.INVALID_ARGUMENTS
    return ErrorCode.NETWORK_ERROR


class TavilyProvider:
    def __init__(self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None):
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ValueError("Invalid Tavily credential.")
        self._key = api_key
        self._transport = transport

    async def _request(self, args: SearchWebArgs) -> _Response:
        query = args.query.strip()
        if not query or Redactor(secrets=(self._key,)).text(query) != query:
            raise DownloadError(ErrorCode.INVALID_ARGUMENTS)
        # Enclose the requested timestamps even for exclusive calendar-day filters.
        start, end = args.since.date(), args.until.date()
        payload = {
            "query": query,
            "topic": "news",
            "search_depth": "basic",
            "max_results": args.limit,
            "include_answer": False,
            "include_raw_content": False,
            "include_published_date": True,
            "start_date": (start - timedelta(days=1) if start > date.min else start).isoformat(),
            "end_date": (
                end + timedelta(days=1)
                if args.until.time() != datetime.min.time() and end < date.max
                else end
            ).isoformat(),
        }
        try:
            async with (
                asyncio.timeout(12),
                httpx.AsyncClient(
                    transport=self._transport, trust_env=False, follow_redirects=False, timeout=10
                ) as client,
                client.stream(
                    "POST",
                    "https://api.tavily.com/search",
                    json=payload,
                    headers={"Authorization": f"Bearer {self._key}", "Accept-Encoding": "identity"},
                ) as response,
            ):
                if response.status_code != 200:
                    raise DownloadError(_status(response.status_code))
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise DownloadError(ErrorCode.EXTRACTION_FAILED)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(chunk) + len(body) > 512 * 1024:
                        raise DownloadError(ErrorCode.EXTRACTION_FAILED)
                    body.extend(chunk)
                return _Response.model_validate_json(body)
        except (TimeoutError, httpx.TimeoutException):
            raise DownloadError(ErrorCode.TIMEOUT) from None
        except httpx.HTTPError:
            raise DownloadError(ErrorCode.NETWORK_ERROR) from None
        except ValueError:
            raise DownloadError(ErrorCode.EXTRACTION_FAILED) from None

    async def search(self, args: SearchWebArgs) -> tuple[list[Publication], list[str]]:
        response = await self._request(args)
        now = datetime.now(UTC)
        items = []
        skipped = 0
        for raw in response.results:
            try:
                hit = _Hit.model_validate(raw)
                url = canonical_url(hit.url)
                title = plain_text(hit.title, 240)
                snippet = plain_text(hit.content or "", 400)
                if (
                    not title
                    or len(url) > 1024
                    or any(self._key in s for s in (url, title, snippet))
                ):
                    raise ValueError
                timestamp = _timestamp(hit.published_date)
                if timestamp and not args.since <= timestamp < args.until:
                    continue
                items.append(
                    Publication(
                        title=title,
                        url=url,
                        publisher=urlsplit(url).hostname or "",
                        snippet=snippet,
                        source_type="web",
                        published_at=timestamp,
                        retrieved_at=now,
                        date_confidence="estimated" if timestamp else "unknown",
                    )
                )
            except (ValueError, DownloadError):
                skipped += 1
        if skipped and skipped == len(response.results):
            raise DownloadError(ErrorCode.EXTRACTION_FAILED)
        return items, (["Skipped invalid search results."] if skipped else [])
