"""REST/JSON client for FEMS (OpenEMS ``Controller.Api.Rest``).

Reading works with the pre-installed read-only app (password ``user``). Writing
channels and every JSON-RPC call need the ReadWrite app (password ``owner``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

from .errors import (
    FeneconAccessError,
    FeneconAuthError,
    FeneconConnectionError,
    FeneconError,
    FeneconNotFoundError,
    FeneconProtocolError,
    FeneconRpcError,
)

READ_PASSWORD = "user"
WRITE_PASSWORD = "owner"

# Longest regex path sent in one GET; longer address lists are split.
_MAX_PATTERN_LEN = 1500


@dataclass(frozen=True, slots=True)
class Channel:
    """One channel as REST reports it."""

    component: str
    name: str
    type: str = ""
    access_mode: str = ""
    unit: str = ""
    text: str = ""
    value: Any = None

    @property
    def address(self) -> str:
        return f"{self.component}/{self.name}"

    @property
    def readable(self) -> bool:
        return self.access_mode != "WO"

    @property
    def writable(self) -> bool:
        return self.access_mode in ("RW", "WO")


def _channel(raw: Any) -> Channel:
    if not isinstance(raw, dict) or "/" not in str(raw.get("address", "")):
        raise FeneconProtocolError(f"Unexpected channel object: {raw!r}")
    component, name = str(raw["address"]).split("/", 1)
    return Channel(
        component=component,
        name=name,
        type=str(raw.get("type", "")),
        access_mode=str(raw.get("accessMode", "")),
        unit=str(raw.get("unit", "")),
        text=str(raw.get("text", "")),
        value=raw.get("value"),
    )


def _alternation(names: Iterable[str]) -> str:
    items = sorted(set(names))
    if len(items) == 1:
        return re.escape(items[0])
    return "(" + "|".join(re.escape(n) for n in items) + ")"


class RestClient:
    """Client for ``http://<host>/rest``.

    A passed-in ``session`` stays owned by the caller. The system accepts only a
    few parallel connections, so requests are limited to ``max_parallel``.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int = 80,
        password: str = READ_PASSWORD,
        username: str = "x",
        session: aiohttp.ClientSession | None = None,
        timeout: float = 10.0,
        max_parallel: int = 2,
    ) -> None:
        self.host = host
        self.port = port
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self._session = session
        self._own_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._limit = asyncio.Semaphore(max_parallel)

    async def close(self) -> None:
        if self._own_session and self._session is not None:
            await self._session.close()
            self._session = None

    # -- reading ---------------------------------------------------------

    async def read(self, component: str, channel: str) -> list[Channel]:
        """Read all channels matching the two (Java) regular expressions."""
        path = f"channel/{quote(component, safe='')}/{quote(channel, safe='')}"
        data = await self._request("GET", path)
        if isinstance(data, list):
            return [_channel(item) for item in data]
        return [_channel(data)]

    async def read_all(self) -> list[Channel]:
        """Read every channel of every component (large; meant for discovery)."""
        return await self.read(".*", ".*")

    async def read_value(self, component: str, channel: str) -> Any:
        """Read one channel by its exact name and return its value."""
        found = await self.read(re.escape(component), re.escape(channel))
        if not found:
            raise FeneconNotFoundError(f"{component}/{channel}")
        return found[0].value

    async def read_many(self, addresses: Iterable[str]) -> dict[str, Channel]:
        """Read the given ``component/channel`` addresses with as few GETs as possible.

        Channels the system does not know are simply missing from the result.
        """
        wanted: dict[str, set[str]] = {}
        for address in addresses:
            component, name = address.split("/", 1)
            wanted.setdefault(component, set()).add(name)
        result: dict[str, Channel] = {}
        for components, names in self._batches(wanted):
            try:
                found = await self.read(_alternation(components), _alternation(names))
            except FeneconNotFoundError:
                continue
            for item in found:
                if item.name in wanted.get(item.component, ()):
                    result[item.address] = item
        return result

    @staticmethod
    def _batches(wanted: Mapping[str, set[str]]) -> list[tuple[list[str], set[str]]]:
        """Group components so that each request's pattern stays short."""
        batches: list[tuple[list[str], set[str]]] = []
        components: list[str] = []
        names: set[str] = set()
        for component, channel_names in wanted.items():
            merged = names | channel_names
            size = sum(len(n) + 1 for n in merged) + sum(len(c) + 1 for c in components)
            if components and size + len(component) > _MAX_PATTERN_LEN:
                batches.append((components, names))
                components, merged = [], set(channel_names)
            components.append(component)
            names = merged
        if components:
            batches.append((components, names))
        return batches

    # -- writing (ReadWrite app) -----------------------------------------

    async def write(self, component: str, channel: str, value: Any) -> None:
        """Write a channel. The value holds only until the API timeout (60 s) expires."""
        path = f"channel/{quote(component, safe='')}/{quote(channel, safe='')}"
        await self._request("POST", path, {"value": value})

    async def jsonrpc(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        """Call a JSON-RPC method on ``/rest/jsonrpc`` and return its result."""
        body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": dict(params or {}),
        }
        data = await self._request("POST", "jsonrpc", body)
        if not isinstance(data, dict):
            raise FeneconProtocolError(f"Unexpected JSON-RPC answer: {data!r}")
        if "error" in data:
            raise _rpc_error(data["error"])
        return data.get("result")

    async def get_edge_config(self) -> dict[str, Any]:
        """Return the system configuration (components with factory, alias, properties)."""
        result = await self.jsonrpc("getEdgeConfig")
        if not isinstance(result, dict) or "components" not in result:
            raise FeneconProtocolError("getEdgeConfig returned no components")
        return result

    async def update_component_config(self, component: str, properties: Mapping[str, Any]) -> None:
        """Change configuration properties of a component.

        Every call is written to the system's flash storage: use it for settings,
        never for closed-loop control.
        """
        await self.jsonrpc(
            "updateComponentConfig",
            {
                "componentId": component,
                "properties": [{"name": k, "value": v} for k, v in properties.items()],
            },
        )

    async def component_json_api(
        self, component: str, method: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        """Call a JSON-RPC method of one component (e.g. ``getModbusProtocol``)."""
        return await self.jsonrpc(
            "componentJsonApi",
            {
                "componentId": component,
                "payload": {
                    "jsonrpc": "2.0",
                    "id": str(uuid.uuid4()),
                    "method": method,
                    "params": dict(params or {}),
                },
            },
        )

    # -- transport -------------------------------------------------------

    async def _request(self, method: str, path: str, body: Any = None) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        url = URL(f"http://{self.host}:{self.port}/rest/{path}", encoded=True)
        try:
            async with (
                self._limit,
                self._session.request(
                    method, url, json=body, headers=self._headers, timeout=self._timeout
                ) as response,
            ):
                status = response.status
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise FeneconConnectionError(f"{self.host}: {err or type(err).__name__}") from err

        data: Any = None
        if text:
            try:
                # The full inventory is megabytes: keep its parsing off the event loop.
                if len(text) > 200_000:
                    data = await asyncio.to_thread(json.loads, text)
                else:
                    data = json.loads(text)
            except ValueError:
                data = None
        if status == 401:
            raise FeneconAuthError("Password rejected")
        if status in (403, 405):
            raise FeneconAccessError(f"{method} {path}: not permitted (HTTP {status})")
        if isinstance(data, dict) and "error" in data and "jsonrpc" in data:
            raise _rpc_error(data["error"])
        if status == 404:
            raise FeneconNotFoundError(path)
        if status >= 400:
            raise FeneconError(f"{method} {path}: HTTP {status} {text[:200]}")
        if data is None and method == "GET":
            raise FeneconProtocolError(f"GET {path}: answer is not JSON")
        return data


def _rpc_error(error: Any) -> FeneconRpcError:
    if isinstance(error, dict):
        return FeneconRpcError(int(error.get("code", 0)), str(error.get("message", "")))
    return FeneconRpcError(0, str(error))
