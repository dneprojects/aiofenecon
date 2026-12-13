"""Async client for the local interfaces of FENECON FEMS (OpenEMS Edge)."""

from .client import Fenecon
from .control import EssMode, PowerHold, modbus_writer, rest_writer
from .discovery import Component, Kind, System, build_system, classify, discover
from .errors import (
    FeneconAccessError,
    FeneconAuthError,
    FeneconConnectionError,
    FeneconError,
    FeneconNotFoundError,
    FeneconProtocolError,
    FeneconRpcError,
    ModbusError,
)
from .modbus import ModbusClient, RegType
from .rest import READ_PASSWORD, WRITE_PASSWORD, Channel, RestClient
from .table import ModbusTable, Register, read_table, read_values, write_value

__version__ = "0.1.0"

__all__ = [
    "READ_PASSWORD",
    "WRITE_PASSWORD",
    "Channel",
    "Component",
    "EssMode",
    "Fenecon",
    "FeneconAccessError",
    "FeneconAuthError",
    "FeneconConnectionError",
    "FeneconError",
    "FeneconNotFoundError",
    "FeneconProtocolError",
    "FeneconRpcError",
    "Kind",
    "ModbusClient",
    "ModbusError",
    "ModbusTable",
    "PowerHold",
    "RegType",
    "Register",
    "RestClient",
    "System",
    "build_system",
    "classify",
    "discover",
    "modbus_writer",
    "read_table",
    "read_values",
    "rest_writer",
    "write_value",
]
