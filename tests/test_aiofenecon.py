"""Library tests against the fake FEMS (real sockets, no mocks)."""

from __future__ import annotations

import asyncio
import math
import struct
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake import FakeModbus, FakeRest, home_channels, home_modbus

from aiofenecon import (
    EssMode,
    Fenecon,
    FeneconAccessError,
    FeneconAuthError,
    FeneconConnectionError,
    FeneconNotFoundError,
    FeneconProtocolError,
    FeneconRpcError,
    Kind,
    ModbusClient,
    ModbusError,
    PowerHold,
    RegType,
    RestClient,
    build_system,
    classify,
    read_table,
    read_values,
)
from aiofenecon.modbus import decode, encode
from aiofenecon.rest import Channel


def run(test: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(test())


# -- REST ---------------------------------------------------------------


def rest_test(readwrite: bool = False, password: str = "user") -> Callable[..., Any]:
    def wrap(body: Callable[[FakeRest, RestClient], Awaitable[None]]) -> Callable[[], None]:
        def test() -> None:
            async def go() -> None:
                fake = FakeRest(home_channels(), readwrite=readwrite)
                port = await fake.start()
                client = RestClient("127.0.0.1", port=port, password=password)
                try:
                    await body(fake, client)
                finally:
                    await client.close()
                    await fake.stop()

            run(go)

        return test

    return wrap


@rest_test()
async def test_read_single_and_regex(fake: FakeRest, rest: RestClient) -> None:
    assert await rest.read_value("_sum", "EssSoc") == 57
    chargers = await rest.read("charger.+", "ActualPower")
    assert {c.address: c.value for c in chargers} == {
        "charger0/ActualPower": 2100,
        "charger1/ActualPower": None,
    }
    assert chargers[0].unit == "W"


@rest_test()
async def test_read_all_marks_write_only(fake: FakeRest, rest: RestClient) -> None:
    inventory = {c.address: c for c in await rest.read_all()}
    assert len(inventory) == len(home_channels())
    setpoint = inventory["ess0/SetActivePowerEquals"]
    assert setpoint.writable and not setpoint.readable and setpoint.value is None


@rest_test()
async def test_read_many_is_one_request_and_exact(fake: FakeRest, rest: RestClient) -> None:
    wanted = ["ess0/Soc", "meter0/ActivePower", "ess0/NoSuchChannel", "nothing0/Soc"]
    result = await rest.read_many(wanted)
    # The cross product also matches ess0/ActivePower; it must not leak into the result.
    assert set(result) == {"ess0/Soc", "meter0/ActivePower"}
    assert fake.requests == 1


def test_read_many_splits_long_patterns() -> None:
    wanted = {
        f"component{i}": {f"Channel{i}WithAVeryLongName{j}" for j in range(20)} for i in range(40)
    }
    batches = RestClient._batches(wanted)
    assert len(batches) > 1
    assert sorted(c for components, _ in batches for c in components) == sorted(wanted)


@rest_test()
async def test_unknown_channel_is_not_found(fake: FakeRest, rest: RestClient) -> None:
    with pytest.raises(FeneconNotFoundError):
        await rest.read_value("ess0", "Nope")


@rest_test(password="wrong")
async def test_wrong_password(fake: FakeRest, rest: RestClient) -> None:
    with pytest.raises(FeneconAuthError):
        await rest.read_value("_sum", "State")


@rest_test(readwrite=False, password="owner")
async def test_write_without_write_app_is_refused(fake: FakeRest, rest: RestClient) -> None:
    with pytest.raises(FeneconAccessError):
        await rest.write("ess0", "SetActivePowerEquals", 1000)
    with pytest.raises(FeneconAccessError):
        await rest.get_edge_config()
    assert fake.writes == []


@rest_test(readwrite=True, password="user")
async def test_guest_cannot_write(fake: FakeRest, rest: RestClient) -> None:
    with pytest.raises(FeneconAccessError):
        await rest.write("ess0", "SetActivePowerEquals", 1000)


@rest_test(readwrite=True, password="owner")
async def test_write_and_config(fake: FakeRest, rest: RestClient) -> None:
    await rest.write("ess0", "SetActivePowerEquals", -3000)
    assert fake.writes == [("ess0/SetActivePowerEquals", -3000)]
    await rest.update_component_config("ctrlEmergencyCapacityReserve0", {"reserveSoc": 20})
    assert fake.config_updates == [
        {
            "componentId": "ctrlEmergencyCapacityReserve0",
            "properties": [{"name": "reserveSoc", "value": 20}],
        }
    ]
    with pytest.raises(FeneconRpcError) as error:
        await rest.jsonrpc("noSuchMethod")
    assert error.value.code == -32601


def test_rest_unreachable() -> None:
    async def go() -> None:
        rest = RestClient("127.0.0.1", port=1, timeout=2)
        try:
            with pytest.raises(FeneconConnectionError):
                await rest.read_value("_sum", "State")
        finally:
            await rest.close()

    run(go)


# -- Modbus codec -------------------------------------------------------


def test_codec_roundtrip_and_undefined() -> None:
    for reg_type, value in [
        (RegType.UINT16, 57),
        (RegType.UINT32, 70000),
        (RegType.FLOAT32, -1200.0),
        (RegType.FLOAT64, 4_200_000.5),
        (RegType.STRING16, "ess0"),
    ]:
        words = encode(reg_type, value)
        assert len(words) == reg_type.words
        assert decode(reg_type, words) == value
    assert decode(RegType.UINT16, [0xFFFF]) is None
    assert decode(RegType.FLOAT32, list(struct.unpack(">2H", struct.pack(">f", math.nan)))) is None
    assert decode(RegType.FLOAT64, list(struct.unpack(">4H", struct.pack(">d", math.nan)))) is None
    assert decode(RegType.STRING16, [0] * 16) is None
    # Zero is a value, not 'undefined'.
    assert decode(RegType.FLOAT32, [0, 0]) == 0.0
    assert decode(RegType.UINT16, [0]) == 0


# -- Modbus table -------------------------------------------------------


def modbus_test(**kwargs: Any) -> Callable[..., Any]:
    def wrap(body: Callable[[FakeModbus, ModbusClient], Awaitable[None]]) -> Callable[[], None]:
        def test() -> None:
            async def go() -> None:
                fake = home_modbus(**kwargs)
                port = await fake.start()
                client = ModbusClient("127.0.0.1", port=port, timeout=0.5)
                try:
                    await body(fake, client)
                finally:
                    await client.close()
                    await fake.stop()

            run(go)

        return test

    return wrap


async def _check_table(fake: FakeModbus, modbus: ModbusClient) -> None:
    table = await read_table(modbus)
    assert table.component_ids() == ["_sum", "ess0"]
    # The addresses FENECON documents.
    assert table.registers["_sum/State"].address == 222
    assert table.registers["_sum/EssSoc"].address == 302
    assert table.registers["_sum/GridActivePower"].address == 315
    assert table.registers["_sum/GridBuyActiveEnergy"].address == 359
    assert table.registers["_sum/GridMode"].address == 417
    assert table.registers["ess0/SetActivePowerEquals"].address == 706
    assert table.registers["ess0/SetActivePowerGreaterOrEquals"].address == 714
    assert table.registers["ess0/SetActivePowerEquals"].writable
    # A nature without a record list is kept, just not decoded.
    assert [n.name for n in table.components[1].natures] == [
        "OpenemsComponent",
        None,
        "ManagedSymmetricEss",
    ]


@modbus_test(length_counts_header=True)
async def test_table_walk(fake: FakeModbus, modbus: ModbusClient) -> None:
    await _check_table(fake, modbus)


@modbus_test(length_counts_header=False)
async def test_table_walk_length_without_header(fake: FakeModbus, modbus: ModbusClient) -> None:
    await _check_table(fake, modbus)


@modbus_test()
async def test_read_values_few_requests(fake: FakeModbus, modbus: ModbusClient) -> None:
    table = await read_table(modbus)
    before = fake.requests
    values = await read_values(modbus, table.of_component("_sum"))
    assert fake.requests - before <= 3
    assert values["_sum/EssSoc"] == 57
    assert values["_sum/GridActivePower"] == -1200.0
    assert values["_sum/GridBuyActiveEnergy"] == 4_200_000.0
    # Not filled in the image: undefined, never 0.
    assert values["_sum/ProductionActivePower"] is None


@modbus_test()
async def test_not_openems(fake: FakeModbus, modbus: ModbusClient) -> None:
    fake.image[0] = 0x1234
    with pytest.raises(FeneconProtocolError):
        await read_table(modbus)


@modbus_test()
async def test_exception_response(fake: FakeModbus, modbus: ModbusClient) -> None:
    with pytest.raises(ModbusError) as error:
        await modbus.read_registers(60000, 2)
    assert error.value.code == 2
    # The connection survives an exception response.
    assert await modbus.read_registers(0, 1) == [0x6201]


@modbus_test()
async def test_silence_then_recovery(fake: FakeModbus, modbus: ModbusClient) -> None:
    fake.mode = "silent"
    with pytest.raises(FeneconConnectionError):
        await modbus.read_registers(0, 1)
    assert not modbus.connected
    fake.mode = "ok"
    assert await modbus.read_registers(0, 1) == [0x6201]


@modbus_test()
async def test_eof_then_recovery(fake: FakeModbus, modbus: ModbusClient) -> None:
    fake.mode = "eof"
    with pytest.raises(FeneconConnectionError):
        await modbus.read_registers(0, 1)
    fake.mode = "ok"
    assert await modbus.read_registers(0, 1) == [0x6201]


@modbus_test()
async def test_foreign_answer_is_rejected(fake: FakeModbus, modbus: ModbusClient) -> None:
    fake.mode = "bad_tid"
    with pytest.raises(FeneconProtocolError):
        await modbus.read_registers(0, 1)
    assert not modbus.connected


def test_modbus_unreachable() -> None:
    async def go() -> None:
        with pytest.raises(FeneconConnectionError):
            await ModbusClient("127.0.0.1", port=1, timeout=2).read_registers(0, 1)

    run(go)


# -- discovery ----------------------------------------------------------


def test_classify() -> None:
    assert classify("ess0", "", {}) is Kind.ESS
    assert classify("batteryInverter0", "", {}) is Kind.BATTERY_INVERTER
    assert classify("battery0", "", {}) is Kind.BATTERY
    assert classify("ctrlEvcs0", "", {}) is Kind.CONTROLLER
    assert classify("_cycle", "", {}) is Kind.SYSTEM
    # The factory wins over a misleading id.
    assert classify("meter2", "PV-Inverter.Kostal", {}) is Kind.PV_INVERTER
    assert classify("charger0", "GoodWe.Charger-PV1", {}) is Kind.CHARGER
    assert classify("x1", "GoodWe.BatteryInverter", {}) is Kind.BATTERY_INVERTER
    # Unknown id: the channels decide.
    assert classify("store9", "", {"Soc": 1, "AllowedChargePower": 1}) is Kind.ESS
    assert classify("heater7", "", {"Level": 1}) is Kind.OTHER


def test_build_system_with_edge_config() -> None:
    inventory = [Channel("ess0", "Soc", value=50), Channel("_meta", "Version", value="2026.11.3")]
    config = {
        "components": {
            "ess0": {"alias": "Speicher", "factoryId": "Ess.Generic.ManagedSymmetric"},
            "ctrlEvcs0": {
                "alias": "",
                "factoryId": "Controller.Evcs",
                "properties": {"chargeMode": "FORCE_CHARGE"},
            },
        }
    }
    config["factories"] = {"Controller.Evcs": {"properties": []}}
    system = build_system(inventory, config)
    assert system.factories == {"Controller.Evcs": {"properties": []}}
    assert system.write_access and system.version == "2026.11.3"
    assert system.components["ess0"].alias == "Speicher"
    # A configured component without channels in the inventory still appears.
    assert system.components["ctrlEvcs0"].properties == {"chargeMode": "FORCE_CHARGE"}
    assert not build_system(inventory).write_access


def system_test(readwrite: bool, password: str, modbus: bool = True) -> Callable[..., Any]:
    def wrap(body: Callable[..., Awaitable[None]]) -> Callable[[], None]:
        def test() -> None:
            async def go() -> None:
                rest = FakeRest(home_channels(), readwrite=readwrite)
                rest.edge_config["components"] = {
                    "ess0": {"alias": "Speicher", "factoryId": "Ess.Generic.ManagedSymmetric"}
                }
                fake_modbus = home_modbus()
                port = await rest.start()
                modbus_port = await fake_modbus.start()
                if not modbus:
                    await fake_modbus.stop()
                client = Fenecon("127.0.0.1", port=port, password=password, modbus_port=modbus_port)
                try:
                    await body(rest, fake_modbus, client)
                finally:
                    await client.close()
                    await rest.stop()
                    if modbus:
                        await fake_modbus.stop()

            run(go)

        return test

    return wrap


@system_test(readwrite=False, password="user")
async def test_discover_read_only(rest: FakeRest, modbus: FakeModbus, client: Fenecon) -> None:
    system = await client.discover()
    assert not system.write_access
    kinds = {c.id: c.kind for c in system.components.values()}
    assert kinds["_sum"] is Kind.SUM
    assert kinds["ess0"] is Kind.ESS
    assert kinds["battery0"] is Kind.BATTERY
    assert kinds["charger1"] is Kind.CHARGER
    assert kinds["meter0"] is Kind.METER
    assert kinds["ctrlEmergencyCapacityReserve0"] is Kind.CONTROLLER
    assert kinds["heater7"] is Kind.OTHER
    assert system.version == "2026.11.3"
    assert system.modbus is not None
    fast = await client.read_modbus()
    assert fast["_sum/EssSoc"] == 57
    # Write-only set-points are not part of a plain read.
    assert "ess0/SetActivePowerEquals" not in fast
    slow = await client.read_rest(["battery0/Soh", "charger1/ActualPower"])
    assert slow["battery0/Soh"].value == 98
    assert slow["charger1/ActualPower"].value is None


@system_test(readwrite=True, password="owner")
async def test_discover_with_write_app(rest: FakeRest, modbus: FakeModbus, client: Fenecon) -> None:
    system = await client.discover()
    assert system.write_access
    assert system.components["ess0"].alias == "Speicher"


@system_test(readwrite=False, password="user", modbus=False)
async def test_discover_without_modbus(rest: FakeRest, modbus: FakeModbus, client: Fenecon) -> None:
    system = await client.discover()
    assert system.modbus is None
    assert client.modbus_addresses == set()
    assert "ess0" in system.components


@system_test(readwrite=False, password="wrong")
async def test_discover_wrong_password(rest: FakeRest, modbus: FakeModbus, client: Fenecon) -> None:
    with pytest.raises(FeneconAuthError):
        await client.discover()


# -- set-point hold -----------------------------------------------------


@system_test(readwrite=True, password="owner")
async def test_hold_over_modbus(rest: FakeRest, modbus: FakeModbus, client: Fenecon) -> None:
    await client.discover()
    hold = client.power_hold(interval=0.05)
    await hold.start(EssMode.EQUALS, -3000)
    assert hold.active and hold.watts == -3000
    await asyncio.sleep(0.18)
    await hold.release()
    assert not hold.active and hold.watts is None
    await asyncio.sleep(0.02)  # a frame already on the wire may still arrive
    count = len(modbus.writes)
    assert count >= 3
    assert all(w == (706, encode(RegType.FLOAT32, -3000.0)) for w in modbus.writes)
    await asyncio.sleep(0.12)
    assert len(modbus.writes) == count  # nothing is sent after the release
    assert rest.writes == []
    # A release in the middle of a request must not poison the connection.
    assert (await client.read_modbus(["_sum/EssSoc"]))["_sum/EssSoc"] == 57


@modbus_test()
async def test_cancelled_request_drops_the_connection(
    fake: FakeModbus, modbus: ModbusClient
) -> None:
    fake.mode = "silent"
    task = asyncio.create_task(modbus.read_registers(0, 1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not modbus.connected
    fake.mode = "ok"
    assert await modbus.read_registers(0, 1) == [0x6201]


@system_test(readwrite=True, password="owner", modbus=False)
async def test_hold_over_rest_with_duration(
    rest: FakeRest, modbus: FakeModbus, client: Fenecon
) -> None:
    await client.discover()
    hold = client.power_hold(interval=0.05)
    await hold.start(EssMode.AT_MOST, 0, duration=0.12)
    await asyncio.sleep(0.3)
    assert not hold.active and hold.mode is None
    assert 2 <= len(rest.writes) <= 3
    assert set(rest.writes) == {("ess0/SetActivePowerLessOrEquals", 0)}


@system_test(readwrite=False, password="user", modbus=False)
async def test_hold_refused_without_write_app(
    rest: FakeRest, modbus: FakeModbus, client: Fenecon
) -> None:
    await client.discover()
    hold = client.power_hold()
    with pytest.raises(FeneconAccessError):
        await hold.start(EssMode.EQUALS, 1000)
    assert not hold.active


def _auto_test(readwrite: bool) -> Callable[..., Any]:
    def wrap(body: Callable[[FakeRest, Fenecon], Awaitable[None]]) -> Callable[[], None]:
        def test() -> None:
            async def go() -> None:
                rest = FakeRest(home_channels(), readwrite=readwrite)
                port = await rest.start()
                client = Fenecon("127.0.0.1", port=port, password=None, modbus_port=None)
                try:
                    await body(rest, client)
                finally:
                    await client.close()
                    await rest.stop()

            run(go)

        return test

    return wrap


@_auto_test(readwrite=True)
async def test_auto_password_uses_write_app(rest: FakeRest, client: Fenecon) -> None:
    system = await client.discover()
    assert system.write_access
    await client.rest.write("ess0", "SetActivePowerEquals", 100)
    assert rest.writes == [("ess0/SetActivePowerEquals", 100)]


@_auto_test(readwrite=False)
async def test_auto_password_falls_back_to_reading(rest: FakeRest, client: Fenecon) -> None:
    system = await client.discover()
    assert not system.write_access
    assert "ess0" in system.components
    assert rest.writes == []


def test_hold_notifies_listeners() -> None:
    async def go() -> None:
        async def write(channel: str, watts: float) -> None:
            return

        hold = PowerHold(write, interval=0.02)
        seen: list[float | None] = []
        remove = hold.add_listener(lambda: seen.append(hold.watts))
        await hold.start(EssMode.EQUALS, 500)
        await hold.start(EssMode.EQUALS, 700)
        await hold.release()
        await hold.release()  # nothing active: no further notification
        await hold.start(EssMode.EQUALS, 900, duration=0.03)
        await asyncio.sleep(0.1)
        assert seen == [500, 700, None, 900, None]
        remove()
        await hold.start(EssMode.EQUALS, 1)
        await hold.release()
        assert len(seen) == 5

    run(go)


def test_hold_survives_a_failed_resend_and_replaces() -> None:
    async def go() -> None:
        calls: list[tuple[str, float]] = []
        fail = {"on": False}

        async def write(channel: str, watts: float) -> None:
            if fail["on"]:
                raise FeneconConnectionError("gone")
            calls.append((channel, watts))

        hold = PowerHold(write, interval=0.03)
        await hold.start(EssMode.EQUALS, 500)
        fail["on"] = True
        await asyncio.sleep(0.08)
        assert hold.active and hold.last_error is not None
        fail["on"] = False
        await asyncio.sleep(0.08)
        assert hold.last_error is None
        await hold.start(EssMode.AT_LEAST, -200)  # replaces the running hold
        await asyncio.sleep(0.05)
        await hold.release()
        assert calls[-1] == ("SetActivePowerGreaterOrEquals", -200)
        assert ("SetActivePowerEquals", 500) not in calls[calls.index(calls[-1]) :]

    run(go)
