"""Find out what a FEMS consists of.

The channel inventory comes from REST with the read-only password. If the write
app is present, ``getEdgeConfig`` adds factory, alias and properties; without it
components are classified by their id and, failing that, by their channels.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .errors import (
    FeneconAccessError,
    FeneconAuthError,
    FeneconError,
    FeneconNotFoundError,
    FeneconRpcError,
)
from .modbus import ModbusClient
from .rest import Channel, RestClient
from .table import ModbusTable, read_table

_LOGGER = logging.getLogger(__name__)


class Kind(StrEnum):
    SUM = "sum"
    META = "meta"
    ESS = "ess"
    BATTERY = "battery"
    BATTERY_INVERTER = "battery_inverter"
    CHARGER = "charger"
    METER = "meter"
    PV_INVERTER = "pv_inverter"
    EVCS = "evcs"
    IO = "io"
    CONTROLLER = "controller"
    SYSTEM = "system"  # internal services such as _cycle or _host
    OTHER = "other"


_BY_ID_PREFIX = {
    "ess": Kind.ESS,
    "battery": Kind.BATTERY,
    "batteryInverter": Kind.BATTERY_INVERTER,
    "charger": Kind.CHARGER,
    "meter": Kind.METER,
    "pvInverter": Kind.PV_INVERTER,
    "evcs": Kind.EVCS,
    "io": Kind.IO,
}
_ID_PREFIX = re.compile(r"^([A-Za-z]+?)\d*$")


def _kind_from_factory(factory: str) -> Kind | None:
    if factory.startswith("Controller."):
        return Kind.CONTROLLER
    if "BatteryInverter" in factory or factory.startswith("Battery-Inverter"):
        return Kind.BATTERY_INVERTER
    if factory.startswith("Battery."):
        return Kind.BATTERY
    if "Charger" in factory:
        return Kind.CHARGER
    if factory.startswith("Evcs."):
        return Kind.EVCS
    if factory.startswith("PV-Inverter"):
        return Kind.PV_INVERTER
    if "Meter" in factory:
        return Kind.METER
    if factory.startswith("Ess.") or ".Ess" in factory:
        return Kind.ESS
    if factory.startswith("IO."):
        return Kind.IO
    return None


def _kind_from_id(component: str) -> Kind | None:
    if component == "_sum":
        return Kind.SUM
    if component == "_meta":
        return Kind.META
    if component.startswith("_"):
        return Kind.SYSTEM
    if component.startswith("ctrl"):
        return Kind.CONTROLLER
    match = _ID_PREFIX.match(component)
    return _BY_ID_PREFIX.get(match.group(1)) if match else None


def _kind_from_channels(names: Mapping[str, Any]) -> Kind:
    if "Soh" in names or "MinCellVoltage" in names:
        return Kind.BATTERY
    if "Soc" in names and "AllowedChargePower" in names:
        return Kind.ESS
    if "ChargePower" in names and "Status" in names:
        return Kind.EVCS
    if "ActualPower" in names:
        return Kind.CHARGER
    if "ActivePowerL1" in names and "ActiveProductionEnergy" in names:
        return Kind.METER
    return Kind.OTHER


def classify(component: str, factory: str, channels: Mapping[str, Any]) -> Kind:
    """Decide what a component is: factory first, then id, then channel signature."""
    return (
        (_kind_from_factory(factory) if factory else None)
        or _kind_from_id(component)
        or _kind_from_channels(channels)
    )


@dataclass(slots=True)
class Component:
    id: str
    kind: Kind
    alias: str = ""
    factory: str = ""
    channels: dict[str, Channel] = field(default_factory=dict)
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class System:
    """Everything discovery learned about one FEMS."""

    components: dict[str, Component] = field(default_factory=dict)
    # True when JSON-RPC answered, i.e. the REST write app accepts the password.
    write_access: bool = False
    modbus: ModbusTable | None = None
    version: str | None = None
    # Factory descriptions from the edge config (property schemas with options).
    factories: dict[str, Any] = field(default_factory=dict)

    def of_kind(self, kind: Kind) -> list[Component]:
        return [c for c in self.components.values() if c.kind is kind]


def build_system(inventory: list[Channel], edge_config: Mapping[str, Any] | None = None) -> System:
    """Assemble the component list from the inventory and the optional edge config."""
    by_component: dict[str, dict[str, Channel]] = {}
    for channel in inventory:
        by_component.setdefault(channel.component, {})[channel.name] = channel

    configured: Mapping[str, Any] = (edge_config or {}).get("components", {})
    system = System(
        write_access=edge_config is not None,
        factories=dict((edge_config or {}).get("factories") or {}),
    )
    for component_id in sorted(set(by_component) | set(configured)):
        channels = by_component.get(component_id, {})
        config = configured.get(component_id) or {}
        factory = str(config.get("factoryId", ""))
        system.components[component_id] = Component(
            id=component_id,
            kind=classify(component_id, factory, channels),
            alias=str(config.get("alias", "")),
            factory=factory,
            channels=channels,
            properties=dict(config.get("properties", {})),
        )
    meta = by_component.get("_meta", {}).get("Version")
    if meta is not None and meta.value is not None:
        system.version = str(meta.value)
    return system


async def discover(rest: RestClient, modbus: ModbusClient | None = None) -> System:
    """Probe the system and return its components.

    Connection and password errors of the first request propagate; the write
    app and Modbus are optional and only narrow what the result offers.
    """
    await rest.read_value("_sum", "State")
    inventory = await rest.read_all()

    edge_config: dict[str, Any] | None
    try:
        edge_config = await rest.get_edge_config()
    except (FeneconAccessError, FeneconAuthError, FeneconNotFoundError, FeneconRpcError) as err:
        _LOGGER.debug("No JSON-RPC access, classifying by id and channels: %s", err)
        edge_config = None

    system = build_system(inventory, edge_config)
    if modbus is not None:
        try:
            system.modbus = await read_table(modbus)
        except FeneconError as err:
            _LOGGER.debug("Modbus/TCP not usable: %s", err)
            await modbus.close()
    return system
