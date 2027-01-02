"""Native OpenWrt UBUS RPC service integration for McuBridge. [SIL-2]

Provides direct IPC with OpenWrt ubusd, enabling LuCI-JS and system utilities
to query status, execute commands, and control MCU peripherals natively.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
import select
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
import tenacity
from google.protobuf.json_format import MessageToDict, ParseDict

from ..protocol import config_schema_pb2, mcu_wire_pb2
from ..protocol import protocol
from ..protocol.protocol import build_ubus_methods
from ..state.storage import LmdbStorageError

logger = structlog.get_logger("mcubridge.service.ubus")

try:
    ubus: Any = importlib.import_module("ubus")
except ImportError as exc:
    logger.debug("Native ubus module unavailable; fallback mode active", error=str(exc))
    ubus = None


def format_ubus_bytes(data: bytes) -> str:
    """Safely decode bytes to UTF-8 or return canonical hex string. [SIL-2]"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return f"<hex:{data.hex()}>"


class UbusService:
    """Manages the lifecycle of McuBridge UBUS object registration on OpenWrt."""

    def __init__(
        self,
        runtime: Any,
        ubus_module: Any = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.runtime = runtime
        self.ubus_backend: Any = ubus_module if ubus_module is not None else ubus
        self.connection: bool | None = None
        self.is_active = False
        self.loop: asyncio.AbstractEventLoop | None = loop
        self._io_lock = threading.Lock()

    def start(
        self,
        max_attempts: int = 5,
        retry_wait: tenacity.wait.wait_base | None = None,
    ) -> bool:
        """Connect to ubusd and register the 'mcubridge' object with bounded backoff."""
        if self.ubus_backend is None:
            logger.debug("python-ubus module not available in this environment; skipping UBUS registration")
            return False
        missing_api = tuple(
            name
            for name in ("connect", "add", "send", "loop", "disconnect")
            if not callable(getattr(self.ubus_backend, name, None))
        )
        if missing_api:
            logger.error("python-ubus backend is missing required API methods", methods=missing_api)
            return False

        def _connect() -> bool:
            try:
                import ctypes
                import ctypes.util

                ubox_lib = ctypes.util.find_library("ubox")
                if ubox_lib:
                    ctypes.CDLL(ubox_lib).uloop_init()
            except (OSError, AttributeError) as exc:
                logger.debug("Optional ubox uloop_init preload skipped", error=str(exc))
            if self.ubus_backend.connect() is not True:
                raise OSError("ubus.connect() did not return True")
            return True

        wait_strategy = (
            retry_wait if retry_wait is not None else tenacity.wait_exponential(multiplier=0.05, min=0.05, max=0.5)
        )
        retryer = tenacity.Retrying(
            stop=tenacity.stop_after_attempt(max_attempts),
            wait=wait_strategy,
            retry=tenacity.retry_if_exception_type((OSError, RuntimeError)),
            reraise=True,
        )

        try:
            self.connection = retryer(_connect)
            self.register_methods()
            self.is_active = True
            logger.info("McuBridge registered successfully on OpenWrt UBUS ('mcubridge')")
            return True
        except (OSError, RuntimeError, tenacity.RetryError) as exc:
            logger.warning("Failed to connect to ubusd after retries", error=str(exc))
            self.stop()
            return False

    def register_methods(self) -> None:
        """Register RPC methods on the active UBUS connection."""
        if self.connection is not True:
            return
        if self.ubus_backend is None or not callable(getattr(self.ubus_backend, "add", None)):
            raise RuntimeError("python-ubus backend has no callable add() API")

        def _make_handler(handler: Any) -> Any:
            handler_name = getattr(handler, "__name__", str(handler))

            def _cb(req: Any, msg: dict[str, Any]) -> None:
                with structlog.contextvars.bound_contextvars(ubus_handler=handler_name):
                    try:
                        res = handler(req, msg)
                        if req and hasattr(req, "reply") and isinstance(res, dict):
                            req.reply(res)
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                        logger.error(
                            "Exception in UBUS handler",
                            handler=handler_name,
                            error=str(exc),
                        )
                        raise

            return _cb

        methods = build_ubus_methods(
            self,
            self.ubus_backend,
            handler_factory=_make_handler,
        )
        self.ubus_backend.add("mcubridge", methods)

    async def run(self) -> None:
        """Pump the blocking UBUS API in a worker thread, leaving asyncio unblocked."""
        if self.connection is not True or self.ubus_backend is None:
            return
        self.loop = asyncio.get_running_loop()
        loop_ubus = getattr(self.ubus_backend, "loop", None)
        if not callable(loop_ubus):
            raise RuntimeError("python-ubus backend has no callable loop() API")
        logger.info("Starting OpenWrt UBUS event loop")
        pump_task = asyncio.create_task(asyncio.to_thread(self.pump_events, loop_ubus))
        try:
            await asyncio.shield(pump_task)
        except asyncio.CancelledError:
            logger.info("OpenWrt UBUS event loop cancelled")
            self.is_active = False
            await pump_task
            self.stop()
            raise

    def detect_ubus_fd(self) -> int | None:
        """Find the underlying socket file descriptor for the connected ubus context."""
        sock_path = getattr(self.ubus_backend, "get_socket_path", lambda: None)() or "/var/run/ubus/ubus.sock"
        proc_fd = Path("/proc/self/fd")
        if not proc_fd.exists():
            return None
        try:
            for fd_entry in proc_fd.iterdir():
                if not fd_entry.name.isdigit():
                    continue
                fd = int(fd_entry.name)
                try:
                    link = str(fd_entry.readlink())
                    if link.startswith("socket:"):
                        s = socket.socket(fileno=fd)
                        try:
                            peer = s.getpeername()
                            if peer == sock_path or (isinstance(peer, str) and "ubus" in peer):
                                return fd
                        except OSError as exc:
                            logger.debug("Failed getting peer name for socket fd", fd=fd, error=str(exc))
                        finally:
                            s.detach()
                except OSError as exc:
                    logger.debug("Failed reading socket link for fd", fd_name=fd_entry.name, error=str(exc))
                    continue
        except OSError as exc:
            logger.debug("Failed inspecting /proc/self/fd for ubus socket", error=str(exc))
        return None

    def pump_events(self, loop_ubus: Any) -> None:
        """Run the native blocking poll off-loop; bounded by select timeout or native loop."""
        sock_fd = self.detect_ubus_fd()
        if sock_fd is not None:
            logger.debug("UBUS event loop using socket select poll", fd=sock_fd)
            while self.is_active:
                try:
                    r, _, _ = select.select([sock_fd], [], [], 0.25)
                except (OSError, ValueError) as exc:
                    logger.debug("UBUS socket select poll interrupted", error=str(exc))
                    break
                if r and self.is_active:
                    try:
                        loop_ubus(0)
                    except (OSError, RuntimeError) as exc:
                        logger.debug("Error in ubus dispatch loop", error=str(exc))
        else:
            logger.debug("UBUS socket FD not found; using fallback native poll")
            while self.is_active:
                try:
                    loop_ubus(250)
                except (OSError, RuntimeError) as exc:
                    logger.debug("Error in ubus dispatch loop", error=str(exc))

    def _call_on_loop(self, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Execute a state-reading callable on the asyncio loop when invoked from another thread."""
        target_loop = self.loop
        if target_loop is not None and target_loop.is_running():
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if current_loop is not target_loop:

                async def _run() -> dict[str, Any]:
                    return fn()

                return self.run_sync(_run())
        return fn()

    def _build_status_payload(self) -> dict[str, Any]:
        state = self.runtime.state
        snapshot = state.build_status_snapshot()
        data = MessageToDict(snapshot, preserving_proto_field_name=True)

        data["connected"] = state.is_connected
        data["synchronized"] = state.is_synchronized
        data["version"] = state.mcu_version_str
        data["capabilities"] = (
            MessageToDict(
                snapshot.bridge.capabilities,
                always_print_fields_with_no_presence=True,
                preserving_proto_field_name=True,
            )
            if snapshot.bridge.HasField("capabilities")
            else {}
        )
        data["clock_status"] = state.clock_status_dict
        data["pin_subscriptions"] = state.pin_subscriptions

        return data

    def ubus_handle_status(self, _req: Any, _msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.status' returning holistic SIL-2 snapshot."""
        return self._call_on_loop(self._build_status_payload)

    def _handle_clock_op(self, sync: bool, _req: Any, _msg: dict[str, Any]) -> dict[str, Any]:
        if not self.runtime.clock_sync:
            return {"status": "error", "message": "Clock service unavailable"}
        if sync:
            return self.run_sync(self.runtime.clock_sync.sync_now())
        return self._call_on_loop(self.runtime.clock_sync.get_status)

    ubus_handle_clock_status = functools.partialmethod(_handle_clock_op, False)
    ubus_handle_clock_sync = functools.partialmethod(_handle_clock_op, True)

    def ubus_handle_pin_subscribe(self, _req: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.pin_subscribe'."""
        if not self.runtime.gpio:
            return {"status": "error", "message": "GPIO service unavailable"}
        norm_msg = dict(msg)
        if "enabled" in norm_msg:
            norm_msg["enabled"] = bool(norm_msg["enabled"])
        proto = mcu_wire_pb2.PinSubscribeRequest()
        ParseDict(norm_msg, proto, ignore_unknown_fields=True)
        pin = proto.pin
        raw_mode = msg.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            mode = raw_mode.strip().upper().removeprefix("PIN_")
        elif proto.mode:
            mode = config_schema_pb2.PinModeType.Name(proto.mode).removeprefix("PIN_")
        else:
            mode = config_schema_pb2.PinModeType.Name(config_schema_pb2.PinModeType.PIN_INPUT).removeprefix("PIN_")
        interval_ms = proto.interval_ms or int(msg.get("interval_ms", protocol.DEFAULT_PIN_INTERVAL_MS))
        hysteresis = proto.hysteresis or int(msg.get("hysteresis", protocol.DEFAULT_PIN_HYSTERESIS))
        enabled = proto.enabled if "enabled" in msg else True
        return self.run_sync(self.runtime.gpio.subscribe_pin(pin, mode, interval_ms, hysteresis, enabled))

    def ubus_handle_link_reset(self, _req: Any, _msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.link_reset'."""
        ok = bool(self.run_sync(self.runtime.reset_link()))
        return {"status": "ok" if ok else "error"}

    def ubus_handle_ping(self, _req: Any, _msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.ping'."""
        state = self.runtime.state
        is_synced = state.is_synchronized
        return {
            "status": "ok" if is_synced else "not_synchronized",
            "connected": state.is_connected,
            "synchronized": is_synced,
        }

    def _run_proto_rpc(
        self,
        msg_cls: type[mcu_wire_pb2.ProcessRunAsync | mcu_wire_pb2.ProcessKill | mcu_wire_pb2.ProcessPoll],
        coro_attr: str,
        _req: Any,
        msg: dict[str, Any],
    ) -> dict[str, Any]:
        proto = msg_cls()
        ParseDict(msg, proto, ignore_unknown_fields=True)
        resp: Any = self.run_sync(getattr(self.runtime, coro_attr)(proto))
        if isinstance(resp, mcu_wire_pb2.ProcessPollResponse):
            data = MessageToDict(resp, always_print_fields_with_no_presence=True, preserving_proto_field_name=True)
            data["status"] = "ok" if resp.status == 0 else "error"
            data["stdout"] = format_ubus_bytes(resp.stdout_data)
            data["stderr"] = format_ubus_bytes(resp.stderr_data)
            data.pop("stdout_data", None)
            data.pop("stderr_data", None)
            return data
        if isinstance(proto, mcu_wire_pb2.ProcessKill):
            return {"status": resp.status, "pid": proto.pid}
        return {"status": "ok", "pid": resp.pid}

    def _handle_pin_write(
        self,
        rpc_method_name: str,
        msg_cls: type[mcu_wire_pb2.DigitalWrite | mcu_wire_pb2.AnalogWrite],
        _req: Any,
        msg: dict[str, Any],
    ) -> dict[str, Any]:
        proto = msg_cls()
        ParseDict(msg, proto, ignore_unknown_fields=True)
        serial_transport = self.runtime.serial
        if not serial_transport:
            return {"status": "error", "message": "Serial service unavailable"}
        rpc_method = getattr(serial_transport.rpcs.rpc.pb.GpioService, rpc_method_name)
        self.schedule_async(serial_transport.invoke_rpc(rpc_method, proto))
        return {"status": "accepted", "pin": proto.pin, "value": proto.value}

    ubus_handle_digital_write = functools.partialmethod(_handle_pin_write, "DigitalWrite", mcu_wire_pb2.DigitalWrite)
    ubus_handle_analog_write = functools.partialmethod(_handle_pin_write, "AnalogWrite", mcu_wire_pb2.AnalogWrite)

    def ubus_handle_mailbox_push(self, _req: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.mailbox_push'."""
        message = str(msg.get("message", ""))
        payload = message.encode("utf-8")
        self.run_sync(self.runtime.mailbox_push(payload))
        return {"status": "accepted", "message_length": len(payload)}

    def ubus_handle_datastore_set(self, _req: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.datastore_set'."""
        key = str(msg.get("key", ""))
        value = str(msg.get("value", ""))
        result = self.run_sync(self.runtime.datastore_put(key, value.encode("utf-8")))
        status = getattr(result, "status", "error")
        return {"status": status, "key": key}

    def ubus_handle_datastore_get(self, _req: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.datastore_get'."""
        proto = mcu_wire_pb2.DatastoreGet()
        ParseDict(msg, proto, ignore_unknown_fields=True)
        key = proto.key
        cache = self.runtime.state.datastore_cache
        if cache is None:
            return {"status": "error", "message": "Datastore cache unavailable"}
        try:
            val: bytes | None = self.run_sync(cache.get(key))
        except (LmdbStorageError, OSError) as exc:
            logger.error("Datastore read failed", key=key, error=str(exc))
            return {"status": "error", "message": "Datastore read failed", "key": key}
        if val is None:
            return {"status": "not_found", "key": key}
        return {"status": "ok", "key": key, "value": format_ubus_bytes(val)}

    def ubus_handle_mailbox_read(self, _req: Any, _msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.mailbox_read'."""
        try:
            item: bytes = self.run_sync(self.runtime.state.mailbox_incoming_queue.popleft())
        except IndexError:
            logger.debug("UBUS mailbox read called on empty queue")
            return {"status": "empty"}
        except (LmdbStorageError, OSError) as exc:
            logger.error("UBUS mailbox read failed", error=str(exc))
            return {"status": "error", "message": "Mailbox read failed"}
        return {"status": "ok", "message": format_ubus_bytes(item)}

    def ubus_handle_file_write(self, _req: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """UBUS RPC handler for 'mcubridge.file_write'."""
        target_path = str(msg.get("path", ""))
        data_str = str(msg.get("data", ""))
        encoding = str(msg.get("encoding", "utf-8")).lower()
        if encoding == "hex":
            try:
                payload = bytes.fromhex(data_str)
            except ValueError:
                return {"status": "error", "message": "data is not valid hex"}
        elif encoding in ("utf-8", "utf8", ""):
            payload = data_str.encode("utf-8")
        else:
            return {"status": "error", "message": f"unsupported encoding: {encoding}"}
        self.schedule_async(self.runtime.file_write(target_path, payload))
        return {"status": "accepted", "path": target_path, "bytes_requested": len(payload)}

    ubus_handle_process_run = functools.partialmethod(_run_proto_rpc, mcu_wire_pb2.ProcessRunAsync, "process_run_async")
    ubus_handle_process_kill = functools.partialmethod(_run_proto_rpc, mcu_wire_pb2.ProcessKill, "process_kill")
    ubus_handle_process_poll = functools.partialmethod(_run_proto_rpc, mcu_wire_pb2.ProcessPoll, "process_poll")

    def run_sync(self, coro: Any) -> Any:
        """Await an async operation from the synchronous UBUS worker thread."""
        timeout = getattr(getattr(self.runtime, "state", None), "serial_response_timeout_ms", 5000) / 1000.0
        target_loop = self.loop
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if target_loop is not None and target_loop.is_running():
            if current_loop is target_loop:
                coro.close()
                raise RuntimeError("run_sync cannot block the asyncio loop; call it from the UBUS worker thread")
            return asyncio.run_coroutine_threadsafe(coro, target_loop).result(timeout=timeout)

        if current_loop is not None:
            coro.close()
            raise RuntimeError("run_sync cannot start a nested event loop; call it from a synchronous thread")
        return asyncio.run(coro)

    def notify(self, event_type: str, data: dict[str, Any]) -> bool:
        """Broadcast a native UBUS event notification (e.g. 'mcubridge.sync')."""
        with self._io_lock:
            if self.connection is not True or not self.is_active or self.ubus_backend is None:
                return False
            send = getattr(self.ubus_backend, "send", None)
            if not callable(send):
                return False
            try:
                return bool(send(f"mcubridge.{event_type}", data))
            except (OSError, RuntimeError) as exc:
                logger.debug("Failed to send UBUS notification", event_name=event_type, error=str(exc))
                return False

    def schedule_async(self, coro: Any) -> None:
        """Schedule a coroutine on the active running asyncio loop."""
        try:
            current_loop = asyncio.get_running_loop()
            current_loop.create_task(coro)
        except RuntimeError:
            loop = self.loop
            if loop is not None and loop.is_running():
                asyncio.run_coroutine_threadsafe(coro, loop)
                return
            asyncio.run(coro)

    def stop(self) -> None:
        """Disconnect from ubusd."""
        with self._io_lock:
            self.is_active = False
            try:
                if self.connection is True and self.ubus_backend is not None:
                    self.ubus_backend.disconnect()
            except (OSError, RuntimeError) as exc:
                logger.debug("Error during UBUS disconnect", error=str(exc))
            finally:
                self.connection = None
                self.loop = None
