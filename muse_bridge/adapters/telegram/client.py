"""Official Telegram Bot API transport. Never expose token-bearing URLs in errors."""
from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import urljoin, urlsplit

import httpx

from ...network import DIRECT_ROUTE, NetworkRoute, resolve_route


HOST = "https://api.telegram.org"
DOWNLOAD_CAP = 20 * 1024 * 1024
UPLOAD_CAP = 50 * 1024 * 1024
PHOTO_CAP = 10 * 1024 * 1024
_FILE_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", re.ASCII)


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, *, status: int = 0, rejected: bool = False,
                 retry_after: int = 0, invalid_markdown: bool = False):
        super().__init__(f"Telegram {method} {'rejected' if rejected else 'not confirmed'}"
                         + (f" (HTTP {status})" if status else ""))
        self.status = status
        self.rejected = rejected
        self.retry_after = retry_after
        self.invalid_markdown = invalid_markdown


class TelegramClient:
    def __init__(self, config, *, network=None, route: NetworkRoute | None = None, transport=None):
        if route is not None:
            active_route = route
        elif network is not None:
            active_route = resolve_route(config.proxy, network, section="adapters.telegram")
        elif transport is not None:
            active_route = DIRECT_ROUTE
        else:
            active_route = resolve_route(config.proxy, None, section="adapters.telegram")
        self.route = active_route
        api_host = self.route.http_url(HOST)
        self._api_prefix = f"{api_host}/bot{config.bot_token}"
        self._file_prefix = f"{api_host}/file/bot{config.bot_token}"
        self._download_timeout = config.download_timeout_s
        self._http = self.route.async_httpx_client(
            transport=transport, follow_redirects=False, timeout=30,
        )

    async def close(self):
        await self._http.aclose()

    async def call(self, method: str, params: dict | None = None, *, files=None, timeout=30):
        payload = params or {}
        kwargs = ({"data": {k: json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                             for k, v in payload.items()}, "files": files}
                  if files else {"json": payload})
        try:
            response = await self._http.post(f"{self._api_prefix}/{method}", timeout=timeout, **kwargs)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramAPIError(method) from None
        status = response.status_code
        if isinstance(body, dict):
            if response.is_success and body.get("ok") is True and "result" in body:
                return body["result"]
            if (400 <= status < 500 and body.get("ok") is False
                    and type(body.get("error_code")) is int and body["error_code"] == status):
                hints = body.get("parameters")
                delay = hints.get("retry_after") if isinstance(hints, dict) else None
                description = body.get("description")
                desc_lower = description.lower() if isinstance(description, str) else ""
                invalid_markdown = (method == "sendMessage" and status == 400 and (
                    desc_lower.startswith("bad request: can't parse entities:")
                    or "entity" in desc_lower
                    or "entities" in desc_lower
                ))
                raise TelegramAPIError(method, status=status, rejected=True,
                                       retry_after=delay if type(delay) is int and delay > 0 else 0,
                                       invalid_markdown=invalid_markdown)
        raise TelegramAPIError(method, status=status)

    async def updates(self, offset: int | None, poll_timeout: int) -> list[dict]:
        params = {"timeout": poll_timeout, "allowed_updates": ["message", "message_reaction"]}
        if offset is not None:
            params["offset"] = offset
        updates = await self.call("getUpdates", params,
                                  timeout=httpx.Timeout(15, read=poll_timeout + 10))
        if not isinstance(updates, list) or any(
            not isinstance(row, dict) or type(row.get("update_id")) is not int or row["update_id"] <= 0
            for row in updates
        ):
            raise TelegramAPIError("getUpdates")
        return sorted(updates, key=lambda row: row["update_id"])

    async def download(self, file_id: str, max_bytes: int) -> bytes:
        cap = min(max_bytes, DOWNLOAD_CAP)
        if cap <= 0 or not isinstance(file_id, str) or not file_id:
            raise ValueError("Telegram attachment has no usable file ID or download limit")
        info = await self.call("getFile", {"file_id": file_id})
        info = info if isinstance(info, dict) else {}
        path = info.get("file_path")
        if not isinstance(path, str) or not _FILE_PATH.fullmatch(path) or any(
            part in {".", ".."} for part in path.split("/")
        ):
            raise ValueError("Telegram attachment has no usable file path")
        size = info.get("file_size")
        if type(size) is int and size > cap:
            raise ValueError("Telegram attachment exceeds download limit")
        try:
            async with self._http.stream("GET", f"{self._file_prefix}/{path}",
                                         timeout=self._download_timeout) as response:
                if not response.is_success:
                    raise TelegramAPIError("file download", status=response.status_code)
                length = response.headers.get("content-length", "")
                if length.isascii() and length.isdecimal() and len(length) <= 20 and int(length) > cap:
                    raise ValueError("Telegram attachment exceeds download limit")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > cap:
                        raise ValueError("Telegram attachment exceeds download limit")
                    data.extend(chunk)
        except httpx.HTTPError:
            raise TelegramAPIError("file download") from None
        return bytes(data)

    @staticmethod
    def _validate_public_url(url: str) -> str:
        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Invalid external media URL")
        host = parsed.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            raise ValueError("Private external media URL rejected")
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                raise ValueError("Private external media URL rejected")
        except ValueError as exc:
            if "rejected" in str(exc):
                raise
        return url.strip()

    async def download_url(self, url: str, max_bytes: int, *, label: str = "file") -> bytes:
        cap = min(max_bytes, UPLOAD_CAP)
        if cap <= 0 or not isinstance(url, str) or not url.strip():
            raise ValueError("Telegram external media has no usable URL or limit")
        current = self._validate_public_url(url)
        try:
            for _ in range(4):
                target = self.route.http_url(current)
                async with self._http.stream("GET", target, timeout=self._download_timeout) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise TelegramAPIError("external media download", status=response.status_code)
                        current = self._validate_public_url(urljoin(current, location))
                        continue
                    if not response.is_success:
                        raise TelegramAPIError("external media download", status=response.status_code)
                    length = response.headers.get("content-length", "")
                    if length.isascii() and length.isdecimal() and len(length) <= 20 and int(length) > cap:
                        raise ValueError(f"Telegram {label} exceeds upload limit ({int(length)} > {cap} bytes)")
                    data = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > cap:
                            raise ValueError(f"Telegram {label} exceeds upload limit (>{cap} bytes)")
                        data.extend(chunk)
                    return bytes(data)
        except httpx.HTTPError:
            raise TelegramAPIError("external media download") from None
        raise TelegramAPIError("external media download")
