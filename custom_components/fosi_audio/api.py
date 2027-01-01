"""Async client for the StreamUnlimited StreamSDK "nSDK" HTTP API.

Reverse-engineered from /jsapi/nsdk-api.js on a Fosi Audio S3
(board FosiS3Stream1832, StreamSDK 1.0.262).

    GET  /api/getData?path=&roles=       -> list, one entry per role
    POST /api/setData  {path, role, value}
    GET  /api/getRows?path=&roles=&from=&to=
    POST /api/event/modifyQueue
    GET  /api/event/pollQueue?queueId=&timeout=

Values are tagged unions: {"type": "i32_", "i32_": 3}
Application errors come back as HTTP 500 with {"error": {"name", "message"}}.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

# Identity nodes in preference order. Node names vary between firmware
# versions, so every individual field is optional.
IDENTITY_PATHS: dict[str, tuple[str, ...]] = {
    "model": ("settings:/system/productName", "settings:/system/modelName"),
    "manufacturer": ("settings:/system/manufacturer",),
    "name": ("settings:/deviceName",),
    "serial": ("settings:/system/serialNumber",),
    "sw_version": ("settings:/system/versionNumber", "settings:/version"),
    "mac": ("settings:/system/primaryMacAddress",),
}

# Ceiling for the whole identity probe. Each miss costs a round trip, and the
# device is regularly slow to answer on wifi, so bound the total rather than
# letting setup stall for timeout * len(IDENTITY_PATHS).
VERIFY_TIMEOUT = 20.0

# How much longer than the server's hold time to allow a long poll before
# giving up on it, so an idle poll is never mistaken for a dead connection.
POLL_TIMEOUT_MARGIN = 10.0


class NsdkError(Exception):
    """Base error."""


class NsdkConnectionError(NsdkError):
    """Device unreachable. Expected regularly if it is on flaky wifi."""


class NsdkPathError(NsdkError):
    """Node does not exist, or is not readable by that role."""


class NsdkUnsupportedError(NsdkError):
    """The server currently exposes none of the known identity paths."""


def encode(value: Any) -> dict[str, Any]:
    """Python value -> tagged union."""
    if isinstance(value, dict):
        return value
    if isinstance(value, bool):
        return {"type": "bool_", "bool_": value}
    if isinstance(value, int):
        return {"type": "i32_", "i32_": value}
    if isinstance(value, float):
        return {"type": "double_", "double_": value}
    return {"type": "string_", "string_": str(value)}


def decode(value: Any) -> Any:
    """Tagged union -> Python value."""
    if not isinstance(value, dict):
        return value
    kind = value.get("type")
    if isinstance(kind, str) and kind in value:
        return value[kind]
    return value


class NsdkClient:
    """Thin async wrapper over the nSDK endpoints."""

    def __init__(
        self,
        host: str,
        session: aiohttp.ClientSession,
        timeout: float = 6.0,
    ) -> None:
        # Zeroconf provides bare IPv6 addresses. Brackets are required in
        # both the API URL and the device's configuration URL.
        if host.count(":") > 1 and not host.startswith("["):
            host = f"[{host}]"
        self._host = host
        self._base = f"http://{host}/api"
        self._session = session
        self._timeout = timeout

    @property
    def host(self) -> str:
        return self._host

    @staticmethod
    def _error_for(status: int, body: str) -> NsdkError:
        """Map an HTTP failure onto the right exception.

        nSDK signals application-layer failures with HTTP 500 and a JSON body
        of {"error": {"name", "message"}}, so a 500 is not necessarily a fault
        - an invalidPath 500 is the documented answer for "no such node".
        """
        message = body[:200]
        try:
            error = json.loads(body).get("error")
            if isinstance(error, dict):
                message = f"{error.get('name')}: {error.get('message')}"
        except (ValueError, AttributeError):
            pass  # body was not the JSON envelope; keep the raw excerpt
        if "invalidPath" in message or "does not exist" in message:
            return NsdkPathError(message)
        return NsdkError(f"HTTP {status}: {message}")

    async def _request(
        self,
        url: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        timeout = aiohttp.ClientTimeout(total=timeout or self._timeout)
        try:
            if payload is None:
                # The query has already been encoded by _url. Passing a str
                # lets yarl rewrite %3A and %2F before the request is sent.
                resp = await self._session.get(
                    URL(url, encoded=True), timeout=timeout, allow_redirects=False
                )
            else:
                # A 307/308 redirect would replay a possibly non-idempotent action.
                resp = await self._session.post(
                    url, json=payload, timeout=timeout, allow_redirects=False
                )

            async with resp:
                body = await resp.text()

                if resp.status >= 300:
                    raise self._error_for(resp.status, body)

                if not body.strip():
                    return None
                try:
                    reply = json.loads(body)
                except ValueError as exc:
                    raise NsdkError("Non-JSON response from device") from exc
                if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
                    raise self._error_for(resp.status, body)
                return reply

        except UnicodeError as exc:
            raise NsdkError("Invalid text in device response") from exc
        except ValueError as exc:
            raise NsdkError("Invalid device URL or response") from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            detail = str(exc) or type(exc).__name__
            raise NsdkConnectionError(f"{self._host} unreachable: {detail}") from exc

    def _url(self, endpoint: str, params: dict[str, str]) -> str:
        params = dict(params)
        # The web UI appends this to defeat caching; harmless and matches it.
        params["_nocache"] = str(int(time.time() * 1000))
        # encodeURIComponent semantics, as nsdk-api.js uses: node paths carry
        # ':' and '/' and the device's parser expects them percent-encoded.
        query = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
        return f"{self._base}{endpoint}?{query}"

    # ---------------------------------------------------------------- API

    async def get_data(self, path: str, roles: str = "value") -> Any:
        return await self._request(
            self._url("/getData", {"path": path, "roles": roles})
        )

    async def set_data(self, path: str, value: Any, role: str = "value") -> Any:
        return await self._request(
            f"{self._base}/setData", {"path": path, "role": role, "value": value}
        )

    async def modify_queue(
        self,
        queue_id: str,
        subscribe: list[dict[str, str]],
        unsubscribe: list[dict[str, str]] | None = None,
    ) -> str:
        """Create or amend an event queue, returning its id.

        An empty queue_id asks the device to create a new queue. Subscription
        entries are {"path": ..., "type": "itemWithValue"}; the other types
        the web client knows about are "item" and "rows".
        """
        reply = await self._request(
            f"{self._base}/event/modifyQueue",
            {
                "queueId": queue_id,
                "subscribe": subscribe,
                "unsubscribe": unsubscribe or [],
            },
        )
        if not isinstance(reply, str) or not reply:
            raise NsdkError(f"modifyQueue returned no queue id: {reply!r}")
        return reply

    async def poll_queue(self, queue_id: str, timeout_ms: int = 30000) -> Any:
        """Long-poll a queue. Returns a list of events, or None on expiry.

        The Python client accepts milliseconds. On the S3, pollQueue uses
        whole seconds on the wire. Round up and allow a transport margin
        so an idle device can return an empty list before the HTTP deadline.
        """
        seconds = max(1, (timeout_ms + 999) // 1000)
        return await self._request(
            self._url(
                "/event/pollQueue", {"queueId": queue_id, "timeout": str(seconds)}
            ),
            timeout=seconds + POLL_TIMEOUT_MARGIN,
        )

    async def get_rows(
        self,
        path: str,
        roles: str = "path,type,value,title",
        frm: int = 0,
        to: int = 200,
    ) -> Any:
        return await self._request(
            self._url(
                "/getRows",
                {"path": path, "roles": roles, "from": str(frm), "to": str(to)},
            )
        )

    # ------------------------------------------------------------ helpers

    async def read(self, path: str) -> Any:
        """Read the `value` role of a node."""
        data = await self.get_data(path, "value")
        if data is None or data == []:
            raise NsdkError(f"Empty getData reply for {path}")
        if isinstance(data, list):
            data = data[0]
        if isinstance(data, dict) and "type" in data:
            kind = data["type"]
            if not isinstance(kind, str) or kind not in data:
                raise NsdkError(f"Malformed value for {path}")
        return decode(data)

    async def write(self, path: str, value: Any) -> Any:
        """Write the `value` role of a node."""
        return await self.set_data(path, encode(value), "value")

    async def activate(self, path: str, value: Any = None) -> Any:
        """Invoke a node - setData with the `activate` role.

        An action node normally takes no argument, and the device wants an
        empty object for that case rather than a tagged union. Anything else
        must be encoded like any other value.
        """
        payload = encode(value) if value is not None else {}
        return await self.set_data(path, payload, "activate")

    async def async_verify(self) -> dict[str, Any]:
        """Require usable identity data while tolerating missing metadata."""
        info: dict[str, Any] = dict.fromkeys(IDENTITY_PATHS)
        failure: NsdkError | None = None
        try:
            async with asyncio.timeout(VERIFY_TIMEOUT):
                for key, paths in IDENTITY_PATHS.items():
                    for path in paths:
                        try:
                            value = await self.read(path)
                        except NsdkPathError:
                            continue
                        except NsdkConnectionError:
                            # Bound the work when the entire device is offline.
                            raise
                        except NsdkError as exc:
                            # A temporary MAC error must never change a device
                            # from a MAC-based unique ID to a host-based one.
                            if key == "mac":
                                raise
                            failure = exc
                            continue
                        if isinstance(value, str) and value.strip():
                            info[key] = value.strip()
                        elif key in ("serial", "sw_version") and type(value) is int:
                            info[key] = str(value)
                        elif value is None or value == "":
                            continue
                        elif key == "mac":
                            raise NsdkError("Malformed device MAC response")
                        else:
                            continue
                        break
        except TimeoutError as exc:
            raise NsdkConnectionError(
                f"{self._host} did not finish the identity probe in "
                f"{VERIFY_TIMEOUT:.0f}s"
            ) from exc

        if not any(info.values()):
            if failure is not None:
                raise failure
            raise NsdkUnsupportedError(
                "responded, but exposes no known StreamSDK node"
            )
        _LOGGER.debug("Identified %s as %s", self._host, info.get("model"))
        return info
