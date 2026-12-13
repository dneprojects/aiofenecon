"""The self-describing OpenEMS Modbus register table.

Layout (``Controller.Api.ModbusTcp``): register 0 holds a hash of "OpenEMS", the
``_meta`` block follows, and from ``FIRST_COMPONENT`` on every configured
component has a block::

    +0   Component-ID (string16)
    +16  block length
    +20  nature block: hash of the nature name, length, records from +2
    ...  further nature blocks, each ``length`` words after the previous one

The table differs per system, so it is walked at runtime. The records inside a
nature are fixed per nature; only natures listed in ``NATURES`` are decoded.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from .errors import FeneconProtocolError, ModbusError
from .modbus import ModbusClient, RegType, decode, encode

FIRST_COMPONENT = 200
_HEADER = 20
_MAX_COMPONENTS = 200
# Registers closer than this are fetched in one read.
_MERGE_GAP = 16


def java_hash16(text: str) -> int:
    """Low 16 bits of Java's ``String.hashCode()``, as OpenEMS stores hashes."""
    value = 0
    for char in text:
        value = (31 * value + ord(char)) & 0xFFFFFFFF
    return value & 0xFFFF


OPENEMS_HASH = java_hash16("OpenEMS")


@dataclass(frozen=True, slots=True)
class Record:
    name: str
    offset: int
    type: RegType
    writable: bool = False


def _records(*items: tuple[str, int, RegType], writable: bool = False) -> tuple[Record, ...]:
    return tuple(Record(name, offset, reg_type, writable) for name, offset, reg_type in items)


_F32 = RegType.FLOAT32
_F64 = RegType.FLOAT64

# Offsets are relative to the first record of the nature block.
# Sum and ManagedSymmetricEss match the addresses FENECON documents.
NATURES: dict[str, tuple[Record, ...]] = {
    "OpenemsComponent": _records(("State", 0, RegType.ENUM16)),
    "Sum": _records(
        ("EssSoc", 0, RegType.UINT16),
        ("EssActivePower", 1, _F32),
        ("EssReactivePower", 7, _F32),
        ("GridActivePower", 13, _F32),
        ("ProductionActivePower", 25, _F32),
        ("ProductionAcActivePower", 29, _F32),
        ("ProductionDcActualPower", 37, _F32),
        ("ConsumptionActivePower", 41, _F32),
        ("EssActiveChargeEnergy", 49, _F64),
        ("EssActiveDischargeEnergy", 53, _F64),
        ("GridBuyActiveEnergy", 57, _F64),
        ("GridSellActiveEnergy", 61, _F64),
        ("ProductionActiveEnergy", 65, _F64),
        ("ProductionAcActiveEnergy", 69, _F64),
        ("ProductionDcActiveEnergy", 73, _F64),
        ("ConsumptionActiveEnergy", 77, _F64),
        ("EssDcChargeEnergy", 81, _F64),
        ("EssDcDischargeEnergy", 85, _F64),
        ("EssDischargePower", 113, _F32),
        ("GridMode", 115, RegType.ENUM16),
    ),
    "ManagedSymmetricEss": _records(
        ("AllowedChargePower", 0, _F32),
        ("AllowedDischargePower", 2, _F32),
    )
    + _records(
        ("SetActivePowerEquals", 4, _F32),
        ("SetReactivePowerEquals", 6, _F32),
        ("SetActivePowerLessOrEquals", 8, _F32),
        ("SetReactivePowerLessOrEquals", 10, _F32),
        ("SetActivePowerGreaterOrEquals", 12, _F32),
        ("SetReactivePowerGreaterOrEquals", 14, _F32),
        writable=True,
    ),
}
_NATURE_BY_HASH = {java_hash16(name): name for name in NATURES}


@dataclass(frozen=True, slots=True)
class NatureBlock:
    hash: int
    name: str | None  # None: a nature this library has no record list for
    address: int  # address of the block header
    length: int


@dataclass(frozen=True, slots=True)
class ComponentBlock:
    id: str
    address: int
    natures: tuple[NatureBlock, ...]


@dataclass(frozen=True, slots=True)
class Register:
    component: str
    channel: str
    address: int
    type: RegType
    writable: bool

    @property
    def key(self) -> str:
        return f"{self.component}/{self.channel}"


@dataclass(slots=True)
class ModbusTable:
    components: list[ComponentBlock] = field(default_factory=list)
    registers: dict[str, Register] = field(default_factory=dict)

    def component_ids(self) -> list[str]:
        return [c.id for c in self.components]

    def of_component(self, component: str) -> list[Register]:
        return [r for r in self.registers.values() if r.component == component]


def _component_id(words: list[int]) -> str | None:
    """The component id in 16 words, or None when they hold something else."""
    value = decode(RegType.STRING16, words)
    if not isinstance(value, str) or not value.isascii():
        return None
    ok = value.replace("_", "").isalnum() and (value[0].isalpha() or value[0] == "_")
    return value if ok else None


async def read_table(client: ModbusClient) -> ModbusTable:
    """Walk the register table of the connected system."""
    first = await client.read_registers(0, 1)
    if first[0] != OPENEMS_HASH:
        raise FeneconProtocolError("Register 0 does not identify an OpenEMS system")

    table = ModbusTable()
    address: int | None = FIRST_COMPONENT
    while address is not None and len(table.components) < _MAX_COMPONENTS:
        start = address
        header = await _try_read(client, start, _HEADER)
        component = _component_id(header[:16]) if header else None
        if header is None or component is None:
            break
        natures, address = await _walk_natures(client, start, header[16])
        table.components.append(ComponentBlock(component, start, natures))
        for nature in natures:
            for record in NATURES.get(nature.name or "", ()):
                register = Register(
                    component,
                    record.name,
                    nature.address + 2 + record.offset,
                    record.type,
                    record.writable,
                )
                table.registers[register.key] = register
    return table


async def _walk_natures(
    client: ModbusClient, start: int, block_length: int
) -> tuple[tuple[NatureBlock, ...], int | None]:
    """Return the nature blocks of a component and the address of the next one.

    Whether ``block_length`` counts the 20-word header is not documented, so the
    walk ends where the next Component-ID (or the end of the table) is found.
    """
    natures: list[NatureBlock] = []
    position = start + _HEADER
    while True:
        consumed = position - start
        if natures and consumed >= block_length:
            peek = await _try_read(client, position, 16)
            if peek is None:
                return tuple(natures), None
            if _component_id(peek) is not None:
                return tuple(natures), position
            if consumed >= block_length + _HEADER:
                return tuple(natures), None
        head = await _try_read(client, position, 2)
        if head is None or head[1] in (0, 0xFFFF) or head[1] < 2:
            return tuple(natures), None
        natures.append(NatureBlock(head[0], _NATURE_BY_HASH.get(head[0]), position, head[1]))
        position += head[1]


async def _try_read(client: ModbusClient, address: int, count: int) -> list[int] | None:
    """Read registers; None when the server rejects the address (end of table)."""
    if address + count > 0x10000:
        return None
    try:
        return await client.read_registers(address, count)
    except ModbusError:
        return None


async def read_values(
    client: ModbusClient, registers: Iterable[Register]
) -> dict[str, int | float | str | None]:
    """Read the given registers with as few requests as possible."""
    ordered = sorted(registers, key=lambda r: r.address)
    values: dict[str, int | float | str | None] = {}
    span: list[Register] = []

    async def flush() -> None:
        if not span:
            return
        start = span[0].address
        end = span[-1].address + span[-1].type.words
        try:
            words = await client.read_registers(start, end - start)
        except ModbusError:
            # A gap inside the span is not readable: fall back to single records.
            for register in span:
                try:
                    part = await client.read_registers(register.address, register.type.words)
                except ModbusError:
                    continue
                values[register.key] = decode(register.type, part)
        else:
            for register in span:
                offset = register.address - start
                values[register.key] = decode(register.type, words[offset:])
        span.clear()

    for register in ordered:
        if span:
            last_end = span[-1].address + span[-1].type.words
            too_far = register.address - last_end > _MERGE_GAP
            too_long = register.address + register.type.words - span[0].address > 125
            if too_far or too_long:
                await flush()
        span.append(register)
    await flush()
    return values


async def write_value(client: ModbusClient, register: Register, value: int | float | str) -> None:
    """Write one register; raises for records the table marks read-only."""
    if not register.writable:
        raise FeneconProtocolError(f"{register.key} is not writable")
    await client.write_registers(register.address, encode(register.type, value))
