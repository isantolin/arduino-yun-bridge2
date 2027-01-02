"""Reusable OpenWrt python-ubus connection and response helpers. [SIL-2]"""

from __future__ import annotations

import contextlib
import importlib
from collections.abc import Generator
from typing import Any, cast

__all__ = ["load_ubus_module", "ubus_call", "ubus_connection", "unwrap_ubus_response"]


def load_ubus_module(log: Any = None) -> Any:
    """Import native OpenWrt python-ubus module, returning None when unavailable."""
    try:
        return importlib.import_module("ubus")
    except (ImportError, TypeError) as exc:
        if log is not None:
            log.debug("Native OpenWrt UBUS module unavailable", error=str(exc))
        return None


@contextlib.contextmanager
def ubus_connection(ubus_module: Any) -> Generator[Any]:
    """Validate and open a native OpenWrt python-ubus connection."""
    if ubus_module is None:
        raise RuntimeError("Native OpenWrt UBUS module unavailable")
    if ubus_module.connect() is not True:
        raise OSError("ubus.connect() did not return True")
    try:
        yield ubus_module
    finally:
        disconnect = getattr(ubus_module, "disconnect", None)
        if callable(disconnect):
            disconnect()


def unwrap_ubus_response(response: Any) -> object:
    """Unwrap the single-element list convention returned by python-ubus.call()."""
    if isinstance(response, list) and response:
        return cast(list[object], response)[0]
    return cast(object, response)


def ubus_call(
    ubus_module: Any,
    obj: str,
    method: str,
    params: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Invoke a UBUS RPC method and return ``(raw_response, unwrapped_dict_or_none)``."""
    with ubus_connection(ubus_module) as conn:
        raw: Any = conn.call(obj, method, params if params is not None else {})
    first = unwrap_ubus_response(raw)
    return raw, cast(dict[str, Any], first) if isinstance(first, dict) else None
