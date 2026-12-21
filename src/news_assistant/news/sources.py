"""Immutable publication metadata and opaque IDs local to one request."""

from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict


class Publication(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    title: str
    url: str
    publisher: str
    source_type: str
    published_at: datetime | None
    retrieved_at: datetime
    snippet: str
    date_confidence: str


class SourceRegistry:
    def __init__(self):
        self._by_id: dict[str, Publication] = {}
        self._ids: dict[str, str] = {}

    def register(self, publication: Publication) -> str:
        if publication.url not in self._ids:
            source_id = "src_" + uuid4().hex
            self._ids[publication.url] = source_id
            self._by_id[source_id] = publication
        return self._ids[publication.url]

    def resolve(self, source_id: str) -> Publication | None:
        return self._by_id.get(source_id)
