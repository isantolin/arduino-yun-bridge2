"""Settings loader for the MCU Bridge daemon.

Configuration is loaded from OpenWrt UCI (package `mcubridge`, section
`general`) with sane defaults for non-OpenWrt environments.

Runtime configuration is intentionally **UCI-only**: environment variables are
not used.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, cast

import structlog
from google.protobuf import json_format
from google.protobuf.descriptor import FieldDescriptor

from mcubridge.protocol import config_schema_pb2
from mcubridge.protocol.structures import validate_config

from ..config.common import (
    get_default_config,
    get_uci_config,
)

logger = structlog.get_logger(__name__)

_PATH_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    f.name
    for f in config_schema_pb2.RuntimeConfig.DESCRIPTOR.fields
    if any(x in f.name for x in ("_dir", "_file", "_root", "serial_port", "cloud_ca", "cloud_cert", "cloud_key"))
)

_TOPIC_AUTH_FIELDS: Final[frozenset[str]] = frozenset(config_schema_pb2.TopicAuthorization.DESCRIPTOR.fields_by_name)


def coerce_bool(v: Any) -> bool:
    """Coerce string, int, or boolean value to boolean. [SIL-2]"""
    return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")


def coerce_path(v: Any) -> str:
    """Normalize file and socket paths, supporting URL schemas and user expansion. [SIL-2]"""
    s_val = str(v).strip()
    is_url = s_val.startswith(("tcp://", "wifi://", "socket://")) or (
        ":" in s_val and not s_val.startswith(("/", "~", "."))
    )
    if is_url:
        return s_val
    if ("~" in s_val or "/" in s_val) and "\n" not in s_val:
        return str(Path(s_val).expanduser().resolve())
    return s_val


def coerce_commands(v: Any) -> list[str]:
    """Coerce commands to a clean list of strings. [SIL-2]"""
    if isinstance(v, (list, tuple)):
        items = cast(list[object] | tuple[object, ...], v)
        return [clean for x in items if (clean := str(x).strip())]
    if isinstance(v, str):
        return v.split()
    return [] if v is None else [str(v)]


RuntimeConfig = config_schema_pb2.RuntimeConfig


def load_raw_config(uci_getter: Callable[[], dict[str, Any]] | None = None) -> tuple[dict[str, Any], str]:
    """Load configuration from defaults and UCI (SIL 2).

    Precedence (highest first): UCI -> Defaults.
    Fallback: Defaults are used if UCI is missing, locked, or corrupt.
    """
    source = "defaults"
    config = get_default_config()

    try:
        # [SIL-2] Resilient load: fail-safe to defaults on any system error
        getter = uci_getter if uci_getter is not None else get_uci_config
        uci_values = getter()
        if uci_values:
            config.update(uci_values)
            source = "uci"
    except (OSError, ValueError, RuntimeError, ImportError) as err:
        # [SIL-2] UCI is optional for system survival. Log error and continue with defaults.
        logger.warning("UCI configuration unavailable or locked (using safe defaults): %s", err)

    return config, source


# [SIL-2] Module-level config source for observability — mutable list avoids `global`
_config_source: list[str] = ["uci"]


def get_config_source() -> str:
    """Return the source of the last loaded configuration ('uci' or 'defaults')."""
    return _config_source[0]


def normalize_config_dict(raw: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
    """Normalize raw dictionary keys and types for Protobuf ParseDict. [SIL-2]"""
    norm: dict[str, Any] = {}
    wildcard_auth: dict[str, bool] = {}
    exact_auth: dict[str, bool] = {}
    secret: bytes | None = None
    fields = config_schema_pb2.RuntimeConfig.DESCRIPTOR.fields_by_name

    for k, v in raw.items():
        if k == "serial_shared_secret":
            if v is not None:
                secret = v if isinstance(v, bytes) else str(v).strip().encode("utf-8")
            continue

        if k == "allowed_commands":
            norm[k] = coerce_commands(v)
            continue

        if (field := fields.get(k)) is not None:
            if field.type == FieldDescriptor.TYPE_BOOL:
                norm[k] = coerce_bool(v)
            elif k in _PATH_FIELD_NAMES:
                norm[k] = coerce_path(v)
            elif field.type == FieldDescriptor.TYPE_STRING:
                norm[k] = str(v).strip() if v is not None else ""
            else:
                norm[k] = v
            continue

        if k.startswith(("cloud_allow_", "allow_")):
            prefix = "cloud_allow_" if k.startswith("cloud_allow_") else "allow_"
            auth_key = k.removeprefix(prefix)
            auth_bool = coerce_bool(v)
            if auth_key in _TOPIC_AUTH_FIELDS:
                exact_auth[auth_key] = auth_bool
            else:
                for auth_field_name in _TOPIC_AUTH_FIELDS:
                    if auth_field_name.startswith(f"{auth_key}_") or auth_field_name == auth_key:
                        wildcard_auth[auth_field_name] = auth_bool
            continue

        norm[k] = v

    auth = wildcard_auth | exact_auth
    if auth:
        norm["topic_authorization"] = auth
    return norm, secret


def load_runtime_config(
    overrides: dict[str, Any] | None = None,
    raw_loader: Callable[[], tuple[dict[str, Any], str]] | None = None,
    uci_getter: Callable[[], dict[str, Any]] | None = None,
) -> RuntimeConfig:
    """Load, normalize, and validate the daemon configuration (SIL 2)."""
    if raw_loader is not None:
        raw_values, source = raw_loader()
    elif uci_getter is not None:
        raw_values, source = load_raw_config(uci_getter=uci_getter)
    else:
        raw_values, source = load_raw_config()
    merged_values = get_default_config() | raw_values
    if overrides:
        merged_values |= overrides
        source = "cli"
    _config_source[0] = source

    msg = config_schema_pb2.RuntimeConfig()
    norm_dict, secret = normalize_config_dict(merged_values)
    try:
        json_format.ParseDict(norm_dict, msg, ignore_unknown_fields=True)
        if secret is not None:
            msg.serial_shared_secret = secret
        validate_config(msg)
        return msg
    except (ValueError, TypeError, json_format.ParseError) as e:
        if source == "uci":
            logger.critical("FATAL: UCI configuration is invalid", error=str(e))
            raise RuntimeError(f"Invalid system configuration: {e}") from e
        logger.critical("Configuration validation failed", error=str(e))
        raise
