"""Holding a power set-point on the storage system.

FEMS drops a written set-point after its API timeout (60 s by default) and falls
back to its own control. ``PowerHold`` therefore resends the value until it is
released or its duration is over. Sign: positive discharges, negative charges.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum

from .errors import FeneconError, FeneconProtocolError
from .modbus import ModbusClient
from .rest import RestClient
from .table import ModbusTable, write_value

_LOGGER = logging.getLogger(__name__)

Writer = Callable[[str, float], Awaitable[None]]


class EssMode(StrEnum):
    """What the set-point constrains; the value is the channel that is written."""

    EQUALS = "SetActivePowerEquals"
    # Upper bound of the power: caps discharging (a negative value forces charging).
    AT_MOST = "SetActivePowerLessOrEquals"
    # Lower bound of the power: caps charging (a positive value forces discharging).
    AT_LEAST = "SetActivePowerGreaterOrEquals"


def rest_writer(rest: RestClient, component: str = "ess0") -> Writer:
    async def write(channel: str, watts: float) -> None:
        await rest.write(component, channel, round(watts))

    return write


def modbus_writer(modbus: ModbusClient, table: ModbusTable, component: str = "ess0") -> Writer:
    async def write(channel: str, watts: float) -> None:
        register = table.registers.get(f"{component}/{channel}")
        if register is None:
            raise FeneconProtocolError(f"{component}/{channel} is not in the Modbus table")
        await write_value(modbus, register, watts)

    return write


class PowerHold:
    """Keeps one set-point alive by resending it every ``interval`` seconds."""

    def __init__(self, write: Writer, *, interval: float = 30.0) -> None:
        self._write = write
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self.mode: EssMode | None = None
        self.watts: float | None = None
        self.last_error: FeneconError | None = None
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` whenever the hold starts, changes or ends."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, mode: EssMode, watts: float, duration: float | None = None) -> None:
        """Write the set-point now (errors raise) and keep it until released.

        A running hold is replaced. ``duration`` in seconds ends it by itself.
        """
        was_active = await self._stop()
        try:
            await self._write(mode.value, watts)
        except BaseException:
            if was_active:
                self._notify()
            raise
        self.mode, self.watts, self.last_error = mode, watts, None
        self._task = asyncio.create_task(self._run(mode, watts, duration))
        self._notify()

    async def release(self) -> None:
        """Stop resending; FEMS takes over when its timeout expires."""
        if await self._stop():
            self._notify()

    async def _stop(self) -> bool:
        """End the resend task; True when a hold was active."""
        task, self._task = self._task, None
        was_active = self.mode is not None
        self.mode = self.watts = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return was_active

    async def _run(self, mode: EssMode, watts: float, duration: float | None) -> None:
        loop = asyncio.get_running_loop()
        end = None if duration is None else loop.time() + duration
        while True:
            pause = self._interval if end is None else min(self._interval, end - loop.time())
            if pause <= 0:
                break
            await asyncio.sleep(pause)
            if end is not None and loop.time() >= end:
                break
            try:
                await self._write(mode.value, watts)
                self.last_error = None
            except FeneconError as err:
                # Keep trying: one lost write is covered by the 60 s timeout.
                self.last_error = err
                _LOGGER.warning("Resending the set-point failed: %s", err)
        self.mode = self.watts = None
        self._notify()
