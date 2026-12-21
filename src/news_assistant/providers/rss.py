"""Allowlisted RSS and Atom feeds. Only parsed publications are cached."""

import asyncio
import io
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import feedparser
from pydantic import Field

from news_assistant.config import ConfigError, SettingsModel
from news_assistant.news.sources import Publication
from news_assistant.providers.normalize import canonical_url, plain_text
from news_assistant.providers.public_http import DownloadError, download, public_url
from news_assistant.tools.contracts import ErrorCode

_TYPES = {
    "application/rss+xml",
    "application/atom+xml",
    "text/xml",
    "application/xml",
    "application/rdf+xml",
}


class Feed(SettingsModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    publisher: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)


class FeedList(SettingsModel):
    feeds: list[Feed] = Field(min_length=1, max_length=20)


def load_feeds(path: Path) -> list[Feed]:
    try:
        with path.open("rb") as stream:
            feeds = FeedList.model_validate(tomllib.load(stream)).feeds
        if len({feed.id for feed in feeds}) != len(feeds):
            raise ValueError
        for feed in feeds:
            public_url(feed.url)
        return feeds
    except (OSError, ValueError, DownloadError):
        raise ConfigError("Invalid RSS allowlist.") from None


def parse_feed(body: bytes, feed: Feed, base: str, now: datetime) -> list[Publication]:
    # Passing a stream prevents feedparser from interpreting bytes as a filename or URL.
    parsed = feedparser.parse(io.BytesIO(body), resolve_relative_uris=False)
    if not parsed.version or (parsed.bozo and not parsed.entries):
        raise DownloadError(ErrorCode.EXTRACTION_FAILED)
    items = []
    for entry in parsed.entries[:500]:
        try:
            title = plain_text(entry["title"], 240)
            link = entry["link"].strip()
            if not title or not link:
                continue
            url = canonical_url(urljoin(base, link))
            if len(url) > 1024:
                continue
            published = entry.get("published_parsed")
            date = published or entry.get("updated_parsed")
            items.append(
                Publication(
                    title=title,
                    url=url,
                    publisher=feed.publisher,
                    source_type="rss",
                    published_at=datetime(*date[:6], tzinfo=UTC) if date else None,
                    retrieved_at=now,
                    date_confidence="confirmed" if published else "updated" if date else "unknown",
                    snippet=plain_text(entry.get("summary", ""), 400),
                )
            )
        except (KeyError, ValueError, DownloadError, TypeError):
            continue
    return items


@dataclass
class _Snapshot:
    items: list[Publication]
    validators: dict[str, str]
    fetched: datetime


class RSSProvider:
    def __init__(self, feeds: list[Feed]):
        self.feeds = {f.id: f for f in feeds}
        self._cache: dict[str, _Snapshot] = {}

    async def read(self, feed_id: str) -> list[Publication]:
        feed = self.feeds[feed_id]
        old = self._cache.get(feed_id)
        now = datetime.now(UTC)
        if old and now - old.fetched >= timedelta(hours=24):
            old = None
        body, headers, base = await download(
            feed.url, accepted=_TYPES, validators=old.validators if old else {}
        )
        if body is None and old:
            return old.items
        if body is None:
            raise DownloadError(ErrorCode.NETWORK_ERROR)
        try:
            items = await asyncio.to_thread(parse_feed, body, feed, base, now)
        except Exception:
            raise DownloadError(ErrorCode.EXTRACTION_FAILED) from None
        validators = {}
        if base == str(public_url(feed.url)):
            for name, key in (("etag", "If-None-Match"), ("last-modified", "If-Modified-Since")):
                value = headers.get(name, "")
                if value and len(value) <= 512 and value.isascii() and value.isprintable():
                    validators[key] = value
        self._cache[feed_id] = _Snapshot(items, validators, now)
        return items
