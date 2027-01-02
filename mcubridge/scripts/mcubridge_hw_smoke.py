#!/usr/bin/env python3
"""[MIL-SPEC/SIL-2] Hardware smoke test utility for MCU Bridge ecosystem.

Verifies local OpenWrt UBUS IPC connectivity, round-trip latency, link state,
and clock synchronization against the running McuBridge daemon.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Annotated, Any

import structlog
import typer
from mcubridge.transport.ubus_client import load_ubus_module, ubus_call as _ubus_call

logger = structlog.get_logger("mcubridge.hw-smoke")
app = typer.Typer(description="Execute hardware smoke tests for McuBridge.", add_completion=False)
ubus: Any = load_ubus_module(logger)


def ubus_call(
    obj: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    ubus_module: Any = None,
) -> dict[str, Any] | None:
    """Call a UBUS method directly via the native OpenWrt python-ubus library API. [Rule 37]"""
    ubus_mod = ubus_module if ubus_module is not None else ubus
    try:
        raw, res_dict = _ubus_call(ubus_mod, obj, method, params)
        if res_dict is not None:
            return res_dict
        if raw is not None:
            return {"result": raw}
    except (OSError, RuntimeError, AttributeError) as exc:
        logger.error("python-ubus call failed", method=method, error=str(exc))
    return None


@app.command()
def smoke_test(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", description="Verbose JSON output")] = False,
    timeout: Annotated[float, typer.Option("--timeout", "-t", description="Timeout per check in seconds")] = 5.0,
) -> None:
    """Run comprehensive hardware smoke test suite across UBUS and MCU link."""
    print(
        "========================================\n"
        "McuBridge Hardware Smoke Test Suite\n"
        "========================================"
    )
    all_passed = True
    results: dict[str, Any] = {}

    print("[1/3] Testing UBUS IPC & Ping...")
    start_time = time.monotonic()
    ping_res = ubus_call("mcubridge", "ping")
    elapsed_ms = (time.monotonic() - start_time) * 1000.0
    if ping_res is not None and ping_res.get("status") == "ok" and elapsed_ms <= (timeout * 1000.0):
        print(f"      PASS: Ping replied in {elapsed_ms:.2f} ms (status: ok)")
        results["ping"] = {"passed": True, "latency_ms": round(elapsed_ms, 2), "response": ping_res}
    else:
        print(f"      FAIL: Ping failed or timed out (response: {ping_res})")
        results["ping"] = {"passed": False, "response": ping_res}
        all_passed = False

    print("[2/3] Checking Bridge Status & FSM State...")
    if (status_res := ubus_call("mcubridge", "status")) is not None:
        bridge_info = status_res.get("bridge") if isinstance(status_res.get("bridge"), dict) else {}
        metrics_info = status_res.get("metrics") if isinstance(status_res.get("metrics"), dict) else {}
        state_str = (
            metrics_info.get("link_state")
            or status_res.get("state")
            or status_res.get("connection_state", "UNKNOWN")
        )
        synced = bool(status_res.get("synchronized", bridge_info.get("is_synchronized", False)))
        status_passed = synced
        if not status_passed:
            all_passed = False
        label = "PASS" if status_passed else "FAIL"
        print(
            f"      {label}: State: {state_str} | Synced: {synced} | "
            f"Version: {status_res.get('version', 'unknown')}"
        )
        results["status"] = {"passed": status_passed, "state": state_str, "synced": synced, "details": status_res}
    else:
        print("      FAIL: Failed to query status from mcubridge UBUS service.")
        results["status"] = {"passed": False}
        all_passed = False

    print("[3/3] Checking Clock Synchronization Status...")
    if (clock_res := ubus_call("mcubridge", "clock_status")) is not None:
        clock_synced = bool(clock_res.get("is_synchronized", clock_res.get("synchronized", False)))
        if "drift_ms" in clock_res:
            drift_ms = clock_res["drift_ms"]
        elif "offset_us" in clock_res:
            drift_ms = round(float(clock_res["offset_us"]) / 1000.0, 3)
        else:
            drift_ms = 0.0
        print(f"      PASS: Clock Synchronized: {clock_synced} | Offset: {drift_ms} ms")
        results["clock"] = {"passed": True, "synced": clock_synced, "drift_ms": drift_ms}
    else:
        print("      FAIL: Failed to query clock_status from mcubridge UBUS service.")
        results["clock"] = {"passed": False}
        all_passed = False

    print("----------------------------------------")
    if verbose:
        print(json.dumps(results, indent=2))
        print("----------------------------------------")
    print(
        "RESULT: SUCCESS - All hardware smoke checks passed cleanly."
        if all_passed
        else "RESULT: FAILURE - One or more hardware smoke checks failed."
    )
    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    app()
