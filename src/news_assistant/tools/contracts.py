"""Strict argument schemas for the eight planned agent tools."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

Text = Annotated[str, Field(min_length=1, max_length=2000)]
Identifier = Annotated[str, Field(min_length=1, max_length=200)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class LimitedArgs(Contract):
    limit: int = Field(default=10, ge=1, le=20)


class TimeWindowArgs(LimitedArgs):
    since: datetime
    until: datetime

    @field_validator("since", "until")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("Dates must have an explicit UTC timezone.")
        return value

    @model_validator(mode="after")
    def ordered_window(self) -> Self:
        if self.since >= self.until:
            raise ValueError("Expected a non-empty [since, until) interval.")
        return self


class SearchRSSArgs(TimeWindowArgs):
    query: Text | None = None
    feed_ids: list[Identifier] | None = Field(default=None, max_length=20)


class SearchWebArgs(TimeWindowArgs):
    query: Text


class SearchArxivArgs(SearchWebArgs):
    pass


class SearchGithubArgs(SearchWebArgs):
    kind: Literal["repositories", "releases"]
    repository: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")] | None = None

    @model_validator(mode="after")
    def releases_need_repository(self) -> Self:
        if self.kind == "releases" and self.repository is None:
            raise ValueError("Releases require an owner/name repository.")
        return self


class ReadArticleArgs(Contract):
    source_id: Identifier


class SearchMemoryArgs(LimitedArgs):
    query: Text | None = None
    kind: Literal["digest", "event", "preference"]


class GetDigestArgs(Contract):
    digest_id: Identifier


class SaveFeedbackArgs(Contract):
    topic: Text
    action: Literal["prefer", "avoid", "reset"]
    reason: Text | None = None


class ErrorCode(StrEnum):
    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    NOT_FOUND = "NOT_FOUND"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    BLOCKED_URL = "BLOCKED_URL"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    DUPLICATE_CALL = "DUPLICATE_CALL"
    CANCELLED = "CANCELLED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ToolError(Contract):
    code: ErrorCode
    message: Text
    retryable: bool = False


class ToolResult(Contract):
    ok: bool
    data: list[JsonValue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: ToolError | None = None

    @model_validator(mode="after")
    def consistent_result(self) -> Self:
        if self.ok and self.error is not None:
            raise ValueError("Successful results cannot contain errors.")
        if not self.ok and (self.error is None or self.data):
            raise ValueError("Failed results need an error and empty data.")
        return self
