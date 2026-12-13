# Changelog

## 0.1.0

- REST/JSON client: read channels (single, regex, batched), write channels, JSON-RPC (`getEdgeConfig`, `updateComponentConfig`, `componentJsonApi`).
- Modbus/TCP client with the OpenEMS register codec; the system's register table is walked at runtime.
- Discovery: components classified by factory, id or channels; detects write access and Modbus.
- `PowerHold` keeps a storage set-point alive by resending it.
