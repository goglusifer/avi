"""Vendor adapters. To support a new vendor, write an adapter and add it to ADAPTERS."""

from .base import PLATFORMS, Adapter, Capability, DeviceError, Paired, PortalLogin, Status, Target, offline_hint
from .generic import GenericAdapter, LenovoAdapter, LgAdapter, LogitechAdapter, TouchControllerAdapter
from .poly import PolyAdapter

ADAPTERS: dict[str, type[Adapter]] = {
    adapter.key: adapter
    for adapter in (
        PolyAdapter,
        LogitechAdapter,
        LenovoAdapter,
        LgAdapter,
        TouchControllerAdapter,
        GenericAdapter,
    )
}

__all__ = [
    "ADAPTERS",
    "PLATFORMS",
    "Adapter",
    "Capability",
    "DeviceError",
    "Paired",
    "PortalLogin",
    "Status",
    "Target",
    "offline_hint",
]
