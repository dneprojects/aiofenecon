"""One object for a FEMS: REST, optional Modbus/TCP, discovery, control."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import aiohttp

from .control import PowerHold, modbus_writer, rest_writer
from .discovery import System, discover
from .errors import FeneconConnectionError, FeneconError
from .modbus import ModbusClient
from .rest import READ_PASSWORD, WRITE_PASSWORD, Channel, RestClient
from .table import read_values


class Fenecon:
    """Client for one system.

    ``modbus_port=None`` disables Modbus/TCP. With the default password only
    reading works; pass ``owner`` to use the write app, or ``None`` to let
    ``discover()`` find out whether the write app answers and use it if so.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int = 80,
        password: str | None = READ_PASSWORD,
        modbus_port: int | None = 502,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.host = host
        self._port = port
        self._session = session
        self._auto = password is None
        self.rest = RestClient(host, port=port, password=password or READ_PASSWORD, session=session)
        self.modbus = ModbusClient(host, port=modbus_port) if modbus_port else None
        self.system: System | None = None

    async def discover(self) -> System:
        if self._auto:
            await self._upgrade_to_write_access()
        self.system = await discover(self.rest, self.modbus)
        return self.system

    async def _upgrade_to_write_access(self) -> None:
        """Switch to the owner password when JSON-RPC answers with it."""
        owner = RestClient(
            self.host, port=self._port, password=WRITE_PASSWORD, session=self._session
        )
        try:
            await owner.get_edge_config()
        except FeneconConnectionError:
            await owner.close()
            raise
        except FeneconError:
            await owner.close()
            return
        await self.rest.close()
        self.rest = owner
        self._auto = False

    async def close(self) -> None:
        if self.modbus is not None:
            await self.modbus.close()
        await self.rest.close()

    @property
    def modbus_addresses(self) -> set[str]:
        """Addresses ``read_modbus`` can deliver."""
        table = self.system.modbus if self.system else None
        return set(table.registers) if table else set()

    async def read_rest(self, addresses: Iterable[str]) -> dict[str, Channel]:
        return await self.rest.read_many(addresses)

    async def read_modbus(
        self, addresses: Iterable[str] | None = None
    ) -> dict[str, int | float | str | None]:
        """Read registers of the walked table (all of them by default)."""
        table = self.system.modbus if self.system else None
        if self.modbus is None or table is None:
            raise FeneconError("Modbus/TCP is not available")
        if addresses is None:
            registers = [r for r in table.registers.values() if not r.writable]
        else:
            registers = [table.registers[a] for a in addresses if a in table.registers]
        return await read_values(self.modbus, registers)

    def power_hold(self, component: str = "ess0", *, interval: float = 30.0) -> PowerHold:
        """A set-point hold for a storage system, over Modbus when it is writable there."""
        table = self.system.modbus if self.system else None
        via_modbus = (
            self.modbus is not None
            and table is not None
            and f"{component}/SetActivePowerEquals" in table.registers
        )
        if via_modbus:
            assert self.modbus is not None and table is not None
            return PowerHold(modbus_writer(self.modbus, table, component), interval=interval)
        return PowerHold(rest_writer(self.rest, component), interval=interval)

    async def update_config(self, component: str, **properties: Any) -> None:
        """Change settings of a component (flash write: not for control loops)."""
        await self.rest.update_component_config(component, properties)
