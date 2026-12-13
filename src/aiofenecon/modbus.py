"""Minimal Modbus/TCP client and the OpenEMS register codec.

Only what FEMS needs: read holding/input registers (FC 3/4) and write registers
(FC 16). One request at a time on one connection, which reconnects on demand.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import struct
from enum import Enum

from .errors import FeneconConnectionError, FeneconProtocolError, ModbusError

_MAX_READ = 125
_MAX_WRITE = 123


class RegType(Enum):
    """OpenEMS Modbus record types with their length in 16-bit words."""

    UINT16 = ("uint16", 1)
    ENUM16 = ("enum16", 1)
    UINT32 = ("uint32", 2)
    UINT64 = ("uint64", 4)
    FLOAT32 = ("float32", 2)
    FLOAT64 = ("float64", 4)
    STRING16 = ("string16", 16)

    @property
    def words(self) -> int:
        return self.value[1]


def decode(reg_type: RegType, words: list[int]) -> int | float | str | None:
    """Decode big-endian register words; ``None`` is the OpenEMS 'undefined' value."""
    raw = struct.pack(f">{reg_type.words}H", *words[: reg_type.words])
    if reg_type in (RegType.UINT16, RegType.ENUM16, RegType.UINT32, RegType.UINT64):
        return None if all(b == 0xFF for b in raw) else int.from_bytes(raw, "big")
    if reg_type is RegType.STRING16:
        return raw.rstrip(b"\x00").decode("ascii", errors="replace") or None
    number: float = struct.unpack(">f" if reg_type is RegType.FLOAT32 else ">d", raw)[0]
    return None if math.isnan(number) else number


def encode(reg_type: RegType, value: int | float | str) -> list[int]:
    """Encode a value into big-endian register words."""
    if reg_type is RegType.STRING16:
        raw = str(value).encode("ascii")[:32].ljust(32, b"\x00")
    elif reg_type is RegType.FLOAT32:
        raw = struct.pack(">f", float(value))
    elif reg_type is RegType.FLOAT64:
        raw = struct.pack(">d", float(value))
    else:
        raw = int(value).to_bytes(reg_type.words * 2, "big")
    return list(struct.unpack(f">{reg_type.words}H", raw))


class ModbusClient:
    """Modbus/TCP client for one unit on one host."""

    def __init__(self, host: str, *, port: int = 502, unit: int = 1, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.unit = unit
        self._timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._transaction = 0

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def connect(self) -> None:
        async with self._lock:
            await self._connect()

    async def close(self) -> None:
        async with self._lock:
            await self._drop()

    async def read_registers(self, address: int, count: int, *, function: int = 3) -> list[int]:
        """Read ``count`` registers from ``address`` (split into legal chunks)."""
        words: list[int] = []
        while count > 0:
            chunk = min(count, _MAX_READ)
            pdu = await self._request(struct.pack(">BHH", function, address, chunk))
            if len(pdu) != 2 + 2 * chunk or pdu[1] != 2 * chunk:
                await self.close()
                raise FeneconProtocolError("Modbus answer has the wrong length")
            words.extend(struct.unpack(f">{chunk}H", pdu[2:]))
            address += chunk
            count -= chunk
        return words

    async def write_registers(self, address: int, words: list[int]) -> None:
        """Write registers with FC 16."""
        if not 0 < len(words) <= _MAX_WRITE:
            raise ValueError("1..123 registers per write")
        head = struct.pack(">BHHB", 16, address, len(words), 2 * len(words))
        await self._request(head + struct.pack(f">{len(words)}H", *words))

    async def _connect(self) -> None:
        if self._writer is not None:
            return
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self._timeout
            )
        except (OSError, TimeoutError) as err:
            raise FeneconConnectionError(f"{self.host}:{self.port}: {err or 'timeout'}") from err

    async def _drop(self) -> None:
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1.0)

    async def _request(self, pdu: bytes) -> bytes:
        async with self._lock:
            await self._connect()
            assert self._reader is not None and self._writer is not None
            self._transaction = (self._transaction + 1) & 0xFFFF
            frame = struct.pack(">HHHB", self._transaction, 0, len(pdu) + 1, self.unit) + pdu
            try:
                self._writer.write(frame)
                await asyncio.wait_for(self._writer.drain(), self._timeout)
                head = await asyncio.wait_for(self._reader.readexactly(7), self._timeout)
                transaction, protocol, length, _unit = struct.unpack(">HHHB", head)
                if protocol != 0 or not 2 <= length <= 254:
                    raise FeneconProtocolError("Not a Modbus/TCP answer")
                answer = await asyncio.wait_for(self._reader.readexactly(length - 1), self._timeout)
            except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
                # After silence or EOF the stream position is unknown: start over.
                await self._drop()
                raise FeneconConnectionError(
                    f"{self.host}:{self.port}: {err or type(err).__name__}"
                ) from err
            except (FeneconProtocolError, asyncio.CancelledError):
                # Cancelled mid-request: its answer would be read by the next one.
                await self._drop()
                raise
            if transaction != self._transaction:
                await self._drop()
                raise FeneconProtocolError("Modbus transaction id mismatch")
            if answer[0] & 0x80:
                raise ModbusError(pdu[0], answer[1] if len(answer) > 1 else 0)
            if answer[0] != pdu[0]:
                await self._drop()
                raise FeneconProtocolError("Modbus answer for another function")
            return answer
