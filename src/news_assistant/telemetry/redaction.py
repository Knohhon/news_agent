"""Bounded diagnostic summaries with explicit-secret and credential redaction."""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from pydantic import JsonValue

_SENSITIVE = re.compile(
    r"api.?key|token|secret|password|authorization|cookie|headers|audio|html|article_text|system_prompt",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_KEY = re.compile(r"\b(?:sk-|tvly-)[A-Za-z0-9_-]+")
_URL = re.compile(r"https?://[^\s\"<>]+")
_LOCAL_PATH = re.compile(r"(?<![\w:/])(?:[A-Za-z]:[\\/]|\\\\|/(?!/))[^\r\n\"<>]+")


@dataclass(frozen=True)
class Redactor:
    secrets: tuple[str, ...] = ()

    def text(self, value: str) -> str:
        value = value.encode("utf-8", errors="replace").decode("utf-8")
        for secret in sorted(filter(None, self.secrets), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        value = _BEARER.sub("Bearer [REDACTED]", value)
        value = _KEY.sub("[REDACTED]", value)

        def scrub_url(match: re.Match[str]) -> str:
            try:
                url = urlsplit(match.group())
                # Strip all query parameters, fragments and URL credentials.
                authority = url.netloc.rsplit("@", 1)[-1]
                return urlunsplit((url.scheme, authority, url.path, "", ""))
            except ValueError:
                return "[REDACTED URL]"

        return _LOCAL_PATH.sub("[REDACTED PATH]", _URL.sub(scrub_url, value))[:2000]

    def clean(self, value: JsonValue, *, depth: int = 0) -> JsonValue:
        if depth > 8:
            return "[TRUNCATED]"
        if isinstance(value, dict):
            return {
                self.text(key): "[REDACTED]"
                if _SENSITIVE.search(key)
                else self.clean(item, depth=depth + 1)
                for key, item in list(value.items())[:100]
            }
        if isinstance(value, list):
            return [self.clean(item, depth=depth + 1) for item in value[:100]]
        if isinstance(value, str):
            return self.text(value)
        return value
