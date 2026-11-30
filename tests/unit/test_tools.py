"""Tool validation never executes handlers or returns raw validation errors."""

import json

import pytest
from pydantic import ValidationError

from news_assistant.tools.contracts import ErrorCode, ToolError, ToolResult
from news_assistant.tools.registry import DEFAULT_TOOLS, ToolRegistry

WINDOW = {"since": "2026-11-29T00:00:00Z", "until": "2026-11-30T00:00:00Z"}


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("search_rss", WINDOW),
        ("search_web", {**WINDOW, "query": "AI"}),
        ("search_arxiv", {**WINDOW, "query": "AI"}),
        ("search_github", {**WINDOW, "query": "AI", "kind": "repositories"}),
        ("read_article", {"source_id": "src_1"}),
        ("search_memory", {"kind": "event"}),
        ("get_digest", {"digest_id": "digest_1"}),
        ("save_feedback", {"topic": "AI", "action": "prefer"}),
    ],
)
def test_eight_tool_contracts_accept_valid_json(name, args):
    result = ToolRegistry().parse_call(name, json.dumps(args))
    assert not isinstance(result, ToolResult)


@pytest.mark.parametrize(
    "args",
    [
        {**WINDOW, "limit": 21},
        {**WINDOW, "limit": 0},
        {**WINDOW, "limit": True},
        {**WINDOW, "limit": "10"},
        {**WINDOW, "since": "2026-11-29T00:00:00"},
        {**WINDOW, "since": "2026-11-29T00:00:00+05:00"},
        {**WINDOW, "since": WINDOW["until"]},
        {**WINDOW, "until": "2026-11-28T00:00:00Z"},
        {**WINDOW, "unknown": "secret-content"},
        {**WINDOW, "feed_ids": ["a"] * 21},
    ],
)
def test_rss_rejects_invalid_window_limit_and_unknown_fields(args):
    result = ToolRegistry().parse_call("search_rss", json.dumps(args))
    assert result.error.code == ErrorCode.INVALID_ARGUMENTS
    assert "secret-content" not in result.model_dump_json()


@pytest.mark.parametrize("raw", ["{", "null", "[]", '{"query": NaN}', " " * 16_385])
def test_bad_json_and_oversized_arguments_return_safe_error(raw):
    result = ToolRegistry().parse_call("search_web", raw)
    assert result.error.code == ErrorCode.INVALID_ARGUMENTS


def test_article_requires_registered_id_contract_not_url_argument():
    result = ToolRegistry().parse_call("read_article", '{"url": "http://localhost"}')
    assert result.error.code == ErrorCode.INVALID_ARGUMENTS


def test_unknown_tool_is_never_resolved_dynamically():
    result = ToolRegistry().parse_call("__import__", "{}")
    assert result.error.code == ErrorCode.NOT_FOUND


def test_releases_require_repository():
    registry = ToolRegistry()
    args = {**WINDOW, "query": "AI", "kind": "releases"}
    assert registry.parse_call("search_github", json.dumps(args)).error
    args["repository"] = "owner/repository"
    assert not isinstance(registry.parse_call("search_github", json.dumps(args)), ToolResult)


def test_schemas_forbid_unknown_fields_and_feedback_only_proposes():
    registry = ToolRegistry()
    assert len(registry.schemas()) == 8
    for schema in registry.schemas():
        assert schema["function"]["parameters"]["additionalProperties"] is False
    assert DEFAULT_TOOLS[-1].side_effect_policy == "propose_feedback"
    with pytest.raises(ValueError, match="Duplicate"):
        ToolRegistry((DEFAULT_TOOLS[0], DEFAULT_TOOLS[0]))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ok": False},
        {"ok": True, "error": ToolError(code=ErrorCode.TIMEOUT, message="Timed out.")},
        {
            "ok": False,
            "data": [1],
            "error": ToolError(code=ErrorCode.TIMEOUT, message="Timed out."),
        },
    ],
)
def test_result_invariants(kwargs):
    with pytest.raises(ValidationError):
        ToolResult(**kwargs)


def test_partial_success_has_warnings_and_no_error():
    result = ToolResult(ok=True, data=[{"source_id": "s1"}], warnings=["One feed unavailable."])
    assert result.error is None
