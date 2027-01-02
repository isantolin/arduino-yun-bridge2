#!/usr/bin/env python3
"""Audit McuBridge status snapshot for SIL-2 / MIL-SPEC integrity and error-free operation."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Annotated, Any, cast

import typer
from google.protobuf.json_format import ParseDict, ParseError
from mcubridge.protocol import cloud_gateway_pb2 as pb

try:
    ubus: Any = importlib.import_module("ubus")
except ImportError as exc:
    sys.stderr.write(f"[DEBUG] Native ubus module not found: {exc}\n")
    ubus = None

app = typer.Typer(
    description="Audit /tmp/mcubridge_status.json for errors, handshake failures, and metric anomalies.",
    add_completion=False,
)


def audit_status_dict(data: dict[str, Any]) -> list[str]:
    """Inspect status dictionary and return list of error descriptions."""
    errors: list[str] = []

    # 1. Simple UBUS status response
    if "connected" in data and "capabilities" in data:
        if not bool(data.get("connected", False)):
            errors.append("McuBridge reports not connected on UBUS")
        if not bool(data.get("synchronized", False)):
            errors.append("McuBridge reports not synchronized on UBUS")
        return errors

    metrics_raw = data.get("metrics", {})
    if not isinstance(metrics_raw, dict):
        return ["Status 'metrics' field is not a dictionary"]

    bridge_raw = data.get("bridge", {})
    if not isinstance(bridge_raw, dict):
        return ["Status 'bridge' field is not a dictionary"]

    # [SIL-2] Parse into strongly-typed Protobuf BridgeStatus message
    status_pb = pb.BridgeStatus()
    try:
        ParseDict(data, status_pb, ignore_unknown_fields=True)
    except (ParseError, ValueError, TypeError) as exc:
        sys.stderr.write(f"[ERROR] Status Protobuf deserialization failed: {exc}\n")
        return [f"Status Protobuf deserialization failed: {exc}"]

    # 2. Cloud spool drop / trim anomalies
    dropped = status_pb.metrics.cloud_spool_dropped_limit
    if dropped > 0:
        errors.append(f"Cloud spool dropped messages limit exceeded (count={dropped})")

    trimmed = status_pb.metrics.cloud_spool_trim_events
    if trimmed > 0:
        errors.append(f"Cloud spool trim events occurred (count={trimmed})")

    # 3. Serial link state
    if "serial_link" in bridge_raw and not status_pb.bridge.serial_link.connected:
        errors.append("Serial link is reported as disconnected")

    # 4. Handshake failures and error streaks
    if "handshake" in bridge_raw:
        hs = status_pb.bridge.handshake
        if hs.last_error:
            errors.append(f"Handshake reported error: {hs.last_error}")

        if hs.failures > 0:
            errors.append(f"Handshake reported {hs.failures} failure(s)")

        if hs.failure_streak > 0:
            errors.append(f"Handshake failure streak active (streak={hs.failure_streak})")

        if hs.fatal_count > 0:
            reason = hs.fatal_reason or "unknown"
            detail = hs.fatal_detail or ""
            errors.append(f"Fatal handshake count={hs.fatal_count} (reason={reason}, detail={detail})")

    return errors


def _resolve_json_payload(raw_json: str | None, status_path: str | None) -> str:
    """Resolve status JSON payload from CLI argument, explicit file, default file, or stdin."""
    if raw_json:
        return raw_json
    if status_path:
        p = Path(status_path)
        if not p.exists():
            print(f"❌ [STATUS AUDIT FAIL] Status file not found: {status_path}", file=sys.stderr)
            sys.exit(1)
        return p.read_text(encoding="utf-8")

    default_path = Path("/tmp/mcubridge_status.json")
    if default_path.exists():
        return default_path.read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()

    print(
        "❌ [STATUS AUDIT FAIL] No status file provided and /tmp/mcubridge_status.json does not exist",
        file=sys.stderr,
    )
    sys.exit(1)


@app.command()
def audit(
    status_path: Annotated[
        str | None,
        typer.Option("--status-path", "-p", description="Path to mcubridge_status.json"),
    ] = None,
    raw_json: Annotated[
        str | None,
        typer.Option("--raw-json", "-j", description="Raw JSON string to audit"),
    ] = None,
    use_ubus: Annotated[
        bool,
        typer.Option("--ubus", "-u", description="Query status directly over OpenWrt UBUS"),
    ] = False,
) -> None:
    """Audit status file, UBUS, or raw JSON content."""
    data: dict[str, Any]

    if use_ubus:
        if ubus is None:
            print("❌ [STATUS AUDIT FAIL] Native python-ubus module is not installed", file=sys.stderr)
            sys.exit(1)
        try:
            if ubus.connect() is not True:
                raise OSError("ubus.connect() did not return True")
            raw_res: Any = ubus.call("mcubridge", "status", {})
            first: object = (
                cast(list[object], raw_res)[0] if isinstance(raw_res, list) and raw_res else cast(object, raw_res)
            )
            if not isinstance(first, dict):
                raise RuntimeError("UBUS status returned invalid payload")
            data = cast(dict[str, Any], first)
        except (OSError, RuntimeError, AttributeError) as e:
            print(f"❌ [STATUS AUDIT FAIL] Failed to query python-ubus: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        json_text = _resolve_json_payload(raw_json, status_path)
        try:
            data = json.loads(json_text)
        except json.JSONDecodeError as e:
            print(f"❌ [STATUS AUDIT FAIL] Failed to parse status JSON: {e}", file=sys.stderr)
            sys.exit(1)

    errors = audit_status_dict(data)
    if errors:
        print("❌ [STATUS AUDIT FAIL] Status snapshot contains active errors:", file=sys.stderr)
        for err in errors:
            print(f"   • {err}", file=sys.stderr)
        sys.exit(1)

    print("✅ [STATUS AUDIT PASS] Status snapshot is clean and healthy (0 errors).")
    sys.exit(0)


if __name__ == "__main__":
    app()
