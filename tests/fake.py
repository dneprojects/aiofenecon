"""A fake FEMS: REST/JSON over aiohttp and a Modbus/TCP server laid out like OpenEMS."""

from __future__ import annotations

import asyncio
import base64
import re
import struct
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

from aiofenecon.modbus import RegType, encode
from aiofenecon.table import NATURES, java_hash16

_PLAIN = re.compile(r"^\w+$")


class FakeRest:
    """REST controller; ``readwrite=False`` behaves like the free read-only app."""

    def __init__(self, channels: dict[str, dict[str, Any]], *, readwrite: bool = False) -> None:
        self.channels = channels
        self.readwrite = readwrite
        self.edge_config: dict[str, Any] = {"components": {}, "factories": {}}
        self.writes: list[tuple[str, Any]] = []
        self.config_updates: list[dict[str, Any]] = []
        self.requests = 0
        app = web.Application()
        app.router.add_get("/rest/channel/{component}/{channel}", self._get)
        app.router.add_post("/rest/channel/{component}/{channel}", self._post)
        app.router.add_post("/rest/jsonrpc", self._jsonrpc)
        self.server = TestServer(app)

    async def start(self) -> int:
        await self.server.start_server()
        assert self.server.port is not None
        return self.server.port

    async def stop(self) -> None:
        await self.server.close()

    @staticmethod
    def _role(request: web.Request) -> str | None:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return None
        password = base64.b64decode(header[6:]).decode().split(":", 1)[1]
        return {"user": "guest", "owner": "owner"}.get(password)

    def _item(self, address: str) -> dict[str, Any]:
        raw = self.channels[address]
        item = {
            "address": address,
            "type": raw.get("type", "INTEGER"),
            "accessMode": raw.get("accessMode", "RO"),
            "text": "",
            "unit": raw.get("unit", ""),
        }
        if item["accessMode"] != "WO":
            item["value"] = raw.get("value")
        return item

    async def _get(self, request: web.Request) -> web.Response:
        self.requests += 1
        if self._role(request) is None:
            return web.Response(status=401)
        component, channel = request.match_info["component"], request.match_info["channel"]
        if _PLAIN.match(component) and _PLAIN.match(channel):
            address = f"{component}/{channel}"
            if address not in self.channels:
                return web.Response(status=404)
            return web.json_response(self._item(address))
        try:
            comp_re, chan_re = re.compile(component), re.compile(channel)
        except re.error:
            return web.Response(status=400)
        found = [
            self._item(address)
            for address in self.channels
            if comp_re.fullmatch(address.split("/")[0]) and chan_re.fullmatch(address.split("/")[1])
        ]
        return web.json_response(found)

    async def _post(self, request: web.Request) -> web.Response:
        role = self._role(request)
        if role is None:
            return web.Response(status=401)
        if not self.readwrite or role != "owner":
            return web.Response(status=403)
        address = f"{request.match_info['component']}/{request.match_info['channel']}"
        self.writes.append((address, (await request.json())["value"]))
        return web.json_response({})

    async def _jsonrpc(self, request: web.Request) -> web.Response:
        role = self._role(request)
        if role is None:
            return web.Response(status=401)
        if not self.readwrite or role != "owner":
            return web.Response(status=403)
        call = await request.json()
        base = {"jsonrpc": "2.0", "id": call["id"]}
        if call["method"] == "getEdgeConfig":
            return web.json_response({**base, "result": self.edge_config})
        if call["method"] == "updateComponentConfig":
            self.config_updates.append(call["params"])
            return web.json_response({**base, "result": {}})
        error = {"code": -32601, "message": "Method not found"}
        return web.json_response({**base, "error": error}, status=400)


class FakeModbus:
    """Modbus/TCP server with an OpenEMS-style table starting at register 200."""

    def __init__(self, *, length_counts_header: bool = True) -> None:
        self.image: dict[int, int] = {0: java_hash16("OpenEMS")}
        self.end = 200
        self._length_counts_header = length_counts_header
        self.mode = "ok"  # ok | silent | eof | bad_tid
        self.writes: list[tuple[int, list[int]]] = []
        self.requests = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    def add_component(self, component: str, natures: list[tuple[str, int, dict[str, Any]]]) -> None:
        """Append a component: natures are (name, block length, {record: value})."""
        start = self.end
        total = 20 + sum(length for _, length, _ in natures)
        self._put(start, encode(RegType.STRING16, component))
        self.image[start + 16] = total if self._length_counts_header else total - 20
        position = start + 20
        for name, length, values in natures:
            self.image[position] = java_hash16(name)
            self.image[position + 1] = length
            records = {r.name: r for r in NATURES.get(name, ())}
            for record_name, value in values.items():
                record = records[record_name]
                self._put(position + 2 + record.offset, encode(record.type, value))
            position += length
        self.end = start + total

    def _put(self, address: int, words: list[int]) -> None:
        for index, word in enumerate(words):
            self.image[address + index] = word

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            while True:
                head = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", head)
                pdu = await reader.readexactly(length - 1)
                self.requests += 1
                if self.mode == "silent":
                    continue
                if self.mode == "eof":
                    return
                if self.mode == "bad_tid":
                    tid ^= 0x1111
                answer = self._answer(pdu)
                writer.write(struct.pack(">HHHB", tid, 0, len(answer) + 1, unit) + answer)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _answer(self, pdu: bytes) -> bytes:
        function = pdu[0]
        if function in (3, 4):
            address, count = struct.unpack(">HH", pdu[1:5])
            if address + count > self.end:
                return bytes([function | 0x80, 2])
            words = [self.image.get(address + i, 0xFFFF) for i in range(count)]
            return bytes([function, 2 * count]) + struct.pack(f">{count}H", *words)
        if function == 16:
            address, count = struct.unpack(">HH", pdu[1:5])
            words = list(struct.unpack(f">{count}H", pdu[6:]))
            self.writes.append((address, words))
            return pdu[:5]
        return bytes([function | 0x80, 1])


def home_channels() -> dict[str, dict[str, Any]]:
    """Channels of a small FENECON Home system."""
    return {
        "_sum/State": {"type": "INTEGER", "value": 0},
        "_sum/EssSoc": {"unit": "%", "value": 57},
        "_sum/GridActivePower": {"unit": "W", "value": -1200},
        "_meta/Version": {"type": "STRING", "value": "2026.11.3"},
        "ess0/Soc": {"unit": "%", "value": 57},
        "ess0/ActivePower": {"unit": "W", "value": 800},
        "ess0/AllowedChargePower": {"unit": "W", "value": 5000},
        "ess0/SetActivePowerEquals": {"unit": "W", "accessMode": "WO"},
        "battery0/Soh": {"unit": "%", "value": 98},
        "battery0/Voltage": {"unit": "V", "value": 230},
        "charger0/ActualPower": {"unit": "W", "value": 2100},
        "charger1/ActualPower": {"unit": "W", "value": None},
        "meter0/ActivePower": {"unit": "W", "value": -1200},
        "meter0/ActivePowerL1": {"unit": "W", "value": -400},
        "meter0/ActiveProductionEnergy": {"unit": "Wh_Σ", "value": 123456},
        "ctrlEmergencyCapacityReserve0/_PropertyReserveSoc": {"value": 10},
        "_cycle/MeasuredCycleTime": {"unit": "ms", "value": 1000},
        "heater7/Level": {"value": 2},
    }


def home_modbus(**kwargs: Any) -> FakeModbus:
    modbus = FakeModbus(**kwargs)
    modbus.add_component(
        "_sum",
        [
            ("OpenemsComponent", 80, {"State": 0}),
            (
                "Sum",
                200,
                {"EssSoc": 57, "GridActivePower": -1200.0, "GridBuyActiveEnergy": 4_200_000.0},
            ),
        ],
    )
    modbus.add_component(
        "ess0",
        [
            ("OpenemsComponent", 80, {"State": 0}),
            ("SymmetricEss", 100, {}),
            ("ManagedSymmetricEss", 100, {"AllowedChargePower": 5000.0}),
        ],
    )
    return modbus
