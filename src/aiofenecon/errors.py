"""Exceptions raised by aiofenecon."""

from __future__ import annotations


class FeneconError(Exception):
    """Base class of all errors."""


class FeneconConnectionError(FeneconError):
    """The system is unreachable, timed out or closed the connection."""


class FeneconAuthError(FeneconError):
    """The password was rejected (HTTP 401)."""


class FeneconAccessError(FeneconError):
    """The request needs write access the system does not grant (no write app)."""


class FeneconNotFoundError(FeneconError):
    """No component/channel matched the request (HTTP 404)."""


class FeneconProtocolError(FeneconError):
    """The system answered with something this library cannot interpret."""


class FeneconRpcError(FeneconError):
    """A JSON-RPC call returned an error object."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message


class ModbusError(FeneconError):
    """The Modbus server answered with an exception response."""

    def __init__(self, function: int, code: int) -> None:
        super().__init__(f"Modbus exception {code} on function {function}")
        self.function = function
        self.code = code
