# aiofenecon

> **Beta, unofficial.** Not affiliated with FENECON GmbH. Built from the public
> interface documentation and tested against a simulated system only.

Async Python client for the local interfaces of FENECON FEMS (OpenEMS Edge):
REST/JSON and Modbus/TCP. Depends only on `aiohttp`.

```python
from aiofenecon import EssMode, Fenecon

fems = Fenecon("192.168.1.50")  # read-only password "user"
system = await fems.discover()  # components, write access, Modbus table
fast = await fems.read_modbus()  # {"_sum/EssSoc": 57, ...}
slow = await fems.read_rest(["battery0/Soh", "meter0/ActivePower"])
await fems.close()
```

Reading works with the pre-installed read apps. Writing needs a paid FEMS write
app and the password `owner`:

```python
fems = Fenecon("192.168.1.50", password="owner")
await fems.discover()
hold = fems.power_hold("ess0")
await hold.start(EssMode.EQUALS, -3000, duration=900)  # charge with 3 kW for 15 min
await hold.release()  # FEMS takes over after its timeout
await fems.update_config("ctrlEmergencyCapacityReserve0", reserveSoc=20)
```

Power sign: positive discharges, negative charges. `update_config` writes to the
system's flash storage; use it for settings, not for control loops.

## Not yet verified on a real system

- `/rest/jsonrpc` on FEMS firmware (taken from the OpenEMS source).
- Regex paths are percent-encoded; the server is assumed to decode them.
- Only the `Sum`, `OpenemsComponent` and `ManagedSymmetricEss` register blocks
  are decoded over Modbus; everything else is read over REST.
