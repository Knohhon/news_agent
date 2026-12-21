"""Extract bounded plain text from a public HTML response without executing scripts."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from news_assistant.news.sources import Publication
from news_assistant.providers.public_http import DownloadError, download
from news_assistant.tools.contracts import ErrorCode

_MAX_CHARS = 6000


@dataclass(frozen=True)
class Article:
    text: str
    retrieved_at: datetime
    truncated: bool


def _extract(body: bytes) -> str:
    # Keep both the parser import and the CPU-bound work off the event loop.
    from trafilatura import extract

    text = extract(
        body,
        output_format="txt",
        include_comments=False,
        include_tables=False,
        prune_xpath="//script|//style|//noscript|//nav|//footer|//form|//*[@hidden]",
    )
    return (text or "").strip()


async def read_article(publication: Publication) -> Article:
    body, _, _ = await download(
        publication.url, accepted={"text/html", "application/xhtml+xml"}, validators={}
    )
    if not body:
        raise DownloadError(ErrorCode.EXTRACTION_FAILED)
    retrieved = datetime.now(UTC)
    try:
        text = await asyncio.to_thread(_extract, body)
    except Exception:
        raise DownloadError(ErrorCode.EXTRACTION_FAILED) from None
    if not text:
        raise DownloadError(ErrorCode.EXTRACTION_FAILED)
    return Article(text[:_MAX_CHARS], retrieved, len(text) > _MAX_CHARS)
