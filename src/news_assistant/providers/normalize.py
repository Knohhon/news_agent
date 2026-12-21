"""Shared normalization for untrusted publisher and search results."""

from html.parser import HTMLParser

from news_assistant.providers.public_http import public_url


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(raw: str, limit: int) -> str:
    parser = _Text()
    parser.feed(raw[:8192])
    parser.close()
    return " ".join(" ".join(parser.parts).split())[:limit]


def canonical_url(raw: str) -> str:
    url = public_url(raw)
    query = b"&".join(
        part
        for part in url.query.split(b"&")
        if not part.split(b"=", 1)[0].lower().startswith(b"utm_")
        and part.split(b"=", 1)[0].lower() not in {b"fbclid", b"gclid"}
    )
    return str(url.copy_with(query=query or None))
