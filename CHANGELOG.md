# Changelog

## 0.3.0

- `System.factories`: factory descriptions from the edge config (property options).

## 0.2.0

- `Fenecon(password=None)` detects the write app and uses it when present.
- `PowerHold.add_listener` reports when a hold starts, changes or ends.

## 0.1.0

- REST/JSON client: read channels (single, regex, batched), write channels, JSON-RPC (`getEdgeConfig`, `updateComponentConfig`, `componentJsonApi`).
- Modbus/TCP client with the OpenEMS register codec; the system's register table is walked at runtime.
- Discovery: components classified by factory, id or channels; detects write access and Modbus.
- `PowerHold` keeps a storage set-point alive by resending it.
