"""Small public HTTP downloads with DNS pinning and manual redirects."""

import asyncio
import socket
from ipaddress import ip_address

import httpx

from news_assistant.tools.contracts import ErrorCode


class DownloadError(Exception):
    def __init__(self, code: ErrorCode):
        super().__init__(code.value)
        self.code = code


def _check_ip(address: str) -> None:
    ip = ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "ipv4_mapped", None):
        raise DownloadError(ErrorCode.BLOCKED_URL)


def public_url(raw: str) -> httpx.URL:
    try:
        url = httpx.URL(raw)
        host = url.raw_host.decode("ascii")
        if (
            url.scheme not in ("http", "https")
            or not host
            or url.userinfo
            or url.port is not None
            or host.rstrip(".").lower().endswith((".localhost", ".local"))
            or host.rstrip(".").lower() == "localhost"
            or "%" in host
            or "\\" in raw
            or any(ord(c) < 32 for c in raw)
        ):
            raise DownloadError(ErrorCode.BLOCKED_URL)
        try:
            ip_address(host)
        except ValueError:
            pass
        else:
            _check_ip(host)
        return url.copy_with(fragment=None)
    except (httpx.InvalidURL, ValueError):
        raise DownloadError(ErrorCode.BLOCKED_URL) from None


async def _resolve(host: str) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    if not records:
        raise DownloadError(ErrorCode.NETWORK_ERROR)
    for record in records:
        _check_ip(record[4][0])
    return records[0][4][0]


async def download(
    raw: str,
    *,
    accepted: set[str],
    validators: dict[str, str],
    max_bytes: int = 2_097_152,
) -> tuple[bytes | None, httpx.Headers, str]:
    """A fresh connection per hop prevents reuse across hosts sharing an IP."""
    url = public_url(raw)
    try:
        async with asyncio.timeout(8):
            for hop in range(4):
                host = url.raw_host.decode("ascii")
                address = await _resolve(host)
                headers = {
                    "Host": url.netloc.decode("ascii"),
                    "Accept-Encoding": "identity",
                    "User-Agent": "NewsAssistant/0.1",
                    **(validators if not hop else {}),
                }
                async with (
                    httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client,
                    client.stream(
                        "GET",
                        url.copy_with(host=address),
                        headers=headers,
                        extensions={"sni_hostname": host},
                    ) as response,
                ):
                    if response.has_redirect_location:
                        url = public_url(str(url.join(response.headers["location"])))
                        continue
                    if response.status_code == 304 and validators and not hop:
                        return None, response.headers, str(url)
                    if response.status_code in (401, 402, 403):
                        raise DownloadError(ErrorCode.AUTH_REQUIRED)
                    if response.status_code in (404, 410):
                        raise DownloadError(ErrorCode.NOT_FOUND)
                    if response.status_code == 429:
                        raise DownloadError(ErrorCode.RATE_LIMITED)
                    if response.status_code != 200:
                        raise DownloadError(ErrorCode.NETWORK_ERROR)
                    mime = response.headers.get("content-type", "").split(";")[0].lower().strip()
                    encoding = response.headers.get("content-encoding", "identity").lower()
                    if mime not in accepted or encoding != "identity":
                        raise DownloadError(ErrorCode.EXTRACTION_FAILED)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > max_bytes:
                            raise DownloadError(ErrorCode.EXTRACTION_FAILED)
                        body.extend(chunk)
                    return bytes(body), response.headers, str(url)
            raise DownloadError(ErrorCode.BLOCKED_URL)
    except (TimeoutError, httpx.TimeoutException):
        raise DownloadError(ErrorCode.TIMEOUT) from None
    except (httpx.InvalidURL, ValueError):
        raise DownloadError(ErrorCode.BLOCKED_URL) from None
    except (OSError, httpx.HTTPError):
        raise DownloadError(ErrorCode.NETWORK_ERROR) from None
