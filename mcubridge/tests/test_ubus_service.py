"""Unit tests for the OpenWrt UbusService component. [SIL-2]"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
import re
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dirty_equals import Contains, IsInstance, IsPartialDict
from hypothesis import given
from hypothesis import strategies as st
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2 as pb
from mcubridge.services.ubus import UbusService
from mcubridge.state.storage import LmdbStorageError
from mcubridge.state.context import RuntimeState, create_runtime_state
from pytest_mock import MockerFixture


class MockRuntimeFacade:
    def __init__(self, config: RuntimeConfig, state: RuntimeState) -> None:
        self.config = config
        self.state = state
        self.process_run_async = AsyncMock(return_value=pb.ProcessRunAsyncResponse(pid=123))
        self.process_kill = AsyncMock(return_value=cloud_gateway_pb2.GenericResponse(status="ok"))
        self.reset_link = AsyncMock(return_value=True)
        self.serial: AsyncMock | None = AsyncMock()
        self.serial.invoke_rpc = AsyncMock(return_value=True)
        self.mailbox_push = AsyncMock(return_value=True)
        self.mailbox_read = AsyncMock(return_value=b"")
        self.datastore_put = AsyncMock(return_value=True)
        self.datastore_get = AsyncMock(return_value=b"")
        self.file_write = AsyncMock(return_value=True)
        self.file_read = AsyncMock(return_value=b"")
        self.file_remove = AsyncMock(return_value=True)
        self.flush_console_queue = AsyncMock()
        self.console_queues: list[Any] = []
        self.ipc_requests: dict[bytes, asyncio.Queue[cloud_gateway_pb2.CloudQueuedPublish]] = {}
        self.clock_sync: MagicMock | None = MagicMock()
        self.gpio: MagicMock | None = MagicMock()
        self.process_poll = AsyncMock(
            return_value=pb.ProcessPollResponse(
                status=0,
                exit_code=0,
                finished=True,
                stdout_data=b"hello stdout",
                stderr_data=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )
        )


def _create_mock_runtime() -> tuple[MockRuntimeFacade, RuntimeState]:
    config = RuntimeConfig()
    state = create_runtime_state(config)
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    state.mcu_version = (2, 8, 8)
    state.mcu_capabilities = pb.Capabilities(watchdog=True, spi=True, sd=True)
    return MockRuntimeFacade(config, state), state


@contextmanager
def _mock_runtime_ctx() -> Generator[MockRuntimeFacade]:
    mock_rt, state = _create_mock_runtime()
    try:
        yield mock_rt
    finally:
        state.cleanup()


@pytest.fixture
def mock_runtime() -> MockRuntimeFacade:
    rt, _ = _create_mock_runtime()
    return rt


@given(version=st.tuples(st.integers(0, 15), st.integers(0, 30), st.integers(0, 99)))
def test_ubus_service_init_and_properties(version: tuple[int, int, int]) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.state.mcu_version = version
        service = UbusService(mock_rt)
        assert not service.is_active
        assert service.connection is None
        assert service.runtime == mock_rt
        assert service.runtime.state.mcu_version == version
    finally:
        state.cleanup()


def test_ubus_service_start_without_ubus_module(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    import mcubridge.services.ubus as ubus_mod

    mocker.patch.object(ubus_mod, "ubus", None)
    service = UbusService(mock_runtime)
    res = service.start()
    assert res is False
    assert not service.is_active


def test_ubus_service_start_with_mock_ubus_success(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.BLOBMSG_TYPE_INT32 = 1
    mock_ubus.BLOBMSG_TYPE_STRING = 2

    mocker.patch.object(ubus_mod, "ubus", mock_ubus)
    service = UbusService(mock_runtime)
    res = service.start()

    assert res is True
    assert service.is_active
    assert service.connection is True
    assert mock_ubus.add.called
    call_args = mock_ubus.add.call_args[0]
    assert call_args[0] == "mcubridge"
    methods = call_args[1]
    assert methods.keys() == Contains(
        "status",
        "digital_write",
        "analog_write",
        "mailbox_push",
        "mailbox_read",
        "datastore_set",
        "datastore_get",
        "file_write",
        "process_run",
        "process_kill",
        "process_poll",
        "link_reset",
        "ping",
    )
    assert methods["digital_write"]["signature"] == {
        "pin": 1,
        "value": 1,
        "ubus_rpc_session": 2,
    }

    service.stop()
    assert not service.is_active
    mock_ubus.disconnect.assert_called_once_with()


def test_ubus_service_start_rejects_missing_api(mock_runtime: MockRuntimeFacade) -> None:
    mock_ubus: Any = MagicMock(spec=["connect"])
    service = UbusService(mock_runtime, ubus_module=mock_ubus)

    assert service.start() is False
    assert not service.is_active


def test_ubus_service_start_preloads_ubox_when_available(
    mock_runtime: MockRuntimeFacade, mocker: MockerFixture
) -> None:
    import ctypes

    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_library = MagicMock()
    mocker.patch("ctypes.util.find_library", return_value="libubox.so")
    mocker.patch.object(ctypes, "CDLL", return_value=mock_library)
    service = UbusService(mock_runtime, ubus_module=mock_ubus)

    assert service.start()
    mock_library.uloop_init.assert_called_once_with()
    service.stop()


@given(err_msg=st.text(min_size=1, max_size=32))
def test_ubus_service_start_with_connection_error(err_msg: str) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus: Any = MagicMock()
        mock_ubus.connect.side_effect = OSError(err_msg)

        with patch.object(ubus_mod, "ubus", mock_ubus):
            service = UbusService(mock_rt)
            res = service.start()

        assert res is False
        assert not service.is_active
    finally:
        state.cleanup()


@given(
    version=st.tuples(st.integers(0, 15), st.integers(0, 30), st.integers(0, 99)),
    watchdog=st.booleans(),
    spi=st.booleans(),
    sd=st.booleans(),
    i2c=st.booleans(),
)
def test_ubus_handle_status(
    version: tuple[int, int, int],
    watchdog: bool,
    spi: bool,
    sd: bool,
    i2c: bool,
) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.state.mcu_version = version
        mock_rt.state.mcu_capabilities = pb.Capabilities(watchdog=watchdog, spi=spi, sd=sd, i2c=i2c)
        service = UbusService(mock_rt)
        status_resp = service.ubus_handle_status(MagicMock(), {})

        assert status_resp == IsPartialDict(
            connected=True,
            synchronized=True,
            version=f"{version[0]}.{version[1]}.{version[2]}",
            capabilities=IsPartialDict(watchdog=watchdog, spi=spi, sd=sd, i2c=i2c),
            metrics=IsInstance(dict),
            bridge=IsInstance(dict),
            system=IsInstance(dict),
            process_stats=IsInstance(list),
        )
    finally:
        state.cleanup()


@given(
    caps=st.dictionaries(
        st.sampled_from(
            (
                "watchdog",
                "debug_frames",
                "debug_io",
                "eeprom",
                "dac",
                "hw_serial1",
                "fpu",
                "logic_3v3",
                "big_buffer",
                "i2c",
                "spi",
                "sd",
                "clock_sync",
            )
        ),
        st.booleans(),
        min_size=1,
        max_size=5,
    )
)
def test_ubus_handle_status_with_dict_caps_and_no_version(caps: dict[str, bool]) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.state.mcu_version = None
        mock_rt.state.mcu_capabilities = caps
        service = UbusService(mock_rt)
        status_resp = service.ubus_handle_status(MagicMock(), {})

        assert status_resp["version"] == "unknown"
        for k, v in caps.items():
            assert status_resp["capabilities"][k] is v

        mock_rt.state.mcu_capabilities = None
        status_resp_none = service.ubus_handle_status(MagicMock(), {})
        assert status_resp_none["capabilities"] == {}
    finally:
        state.cleanup()


def test_ubus_register_methods_noop_when_conn_none(mock_runtime: MockRuntimeFacade) -> None:
    service = UbusService(mock_runtime)
    service.register_methods()
    assert not service.is_active


def test_ubus_schedule_async_without_running_loop(mock_runtime: MockRuntimeFacade) -> None:
    service = UbusService(mock_runtime)
    ran = [False]

    async def sample_coro() -> None:
        ran[0] = True

    service.schedule_async(sample_coro())
    assert ran[0] is True


async def _verify_ubus_run_pumps_native_loop(iterations: int) -> bool:
    with _mock_runtime_ctx() as mock_rt:
        mock_ubus: Any = MagicMock()
        mock_ubus.connect.return_value = True
        service = UbusService(mock_rt, ubus_module=mock_ubus)
        assert service.start()

        main_thread_id = threading.get_ident()
        worker_thread_ids: list[int] = []

        def finish_poll(timeout_ms: int) -> None:
            assert timeout_ms == 250
            worker_thread_ids.append(threading.get_ident())
            if len(worker_thread_ids) >= iterations:
                service.is_active = False

        mock_ubus.loop.side_effect = finish_poll
        await service.run()

        assert len(worker_thread_ids) == iterations
        assert all(tid != main_thread_id for tid in worker_thread_ids)
        service.stop()
    return True


@given(iterations=st.integers(1, 3))
def test_ubus_run_pumps_native_loop_on_worker_thread(iterations: int) -> None:
    assert asyncio.run(_verify_ubus_run_pumps_native_loop(iterations))


async def _verify_run_sync_bridges_worker_thread(result_val: str) -> bool:
    with _mock_runtime_ctx() as mock_rt:
        service = UbusService(mock_rt, loop=asyncio.get_running_loop())
        result = await asyncio.to_thread(service.run_sync, asyncio.sleep(0, result=result_val))
        assert result == result_val
    return True


@given(result_val=st.text(min_size=1, max_size=24))
def test_run_sync_bridges_worker_thread_to_running_loop(result_val: str) -> None:
    assert asyncio.run(_verify_run_sync_bridges_worker_thread(result_val))


@given(err_msg=st.text(min_size=1, max_size=32))
def test_ubus_stop_with_close_oserror(err_msg: str) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus: Any = MagicMock()
        mock_ubus.connect.return_value = True
        mock_ubus.disconnect.side_effect = OSError(err_msg)

        with patch.object(ubus_mod, "ubus", mock_ubus):
            service = UbusService(mock_rt)
            service.start()
            assert service.is_active

            service.stop()
            assert not service.is_active
            assert service.connection is None
    finally:
        state.cleanup()


@given(pin=st.integers(0, 255), value=st.integers(0, 1023))
def test_ubus_handle_pin_write_serial_none(pin: int, value: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.serial = None
        service = UbusService(mock_rt)
        res = service.ubus_handle_digital_write(None, {"pin": pin, "value": value})
        assert res == {"status": "error", "message": "Serial service unavailable"}
        res_analog = service.ubus_handle_analog_write(None, {"pin": pin, "value": value})
        assert res_analog == {"status": "error", "message": "Serial service unavailable"}
    finally:
        state.cleanup()


@given(
    command=st.text(min_size=1, max_size=64).filter(lambda s: "\x00" not in s),
    pid=st.integers(1, 65535),
)
def test_ubus_handle_process_run_sync(command: str, pid: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.process_run_async = AsyncMock(return_value=pb.ProcessRunAsyncResponse(pid=pid))
        service = UbusService(mock_rt)
        res = service.ubus_handle_process_run(MagicMock(), {"command": command})
        assert res == {"status": "ok", "pid": pid}
        mock_rt.process_run_async.assert_awaited_once_with(pb.ProcessRunAsync(command=command))
    finally:
        state.cleanup()


@given(pid=st.integers(1, 65535))
def test_ubus_handle_process_kill_sync(pid: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)
        res = service.ubus_handle_process_kill(MagicMock(), {"pid": pid})
        assert res == {"status": "ok", "pid": pid}
        mock_rt.process_kill.assert_awaited_once_with(pb.ProcessKill(pid=pid))
    finally:
        state.cleanup()


@given(pid=st.integers(1, 65535))
def test_ubus_handle_process_kill_failure(pid: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.process_kill = AsyncMock(return_value=cloud_gateway_pb2.GenericResponse(status="error"))
        service = UbusService(mock_rt)
        res = service.ubus_handle_process_kill(MagicMock(), {"pid": pid})
        assert res == {"status": "error", "pid": pid}
    finally:
        state.cleanup()


@given(
    pid=st.integers(1, 65535),
    exit_code=st.integers(0, 255),
    finished=st.booleans(),
    stdout_text=st.text(max_size=64),
    stderr_text=st.text(max_size=64),
)
def test_ubus_handle_process_poll_sync(
    pid: int,
    exit_code: int,
    finished: bool,
    stdout_text: str,
    stderr_text: str,
) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.process_poll = AsyncMock(
            return_value=pb.ProcessPollResponse(
                status=0,
                exit_code=exit_code,
                finished=finished,
                stdout_data=stdout_text.encode("utf-8"),
                stderr_data=stderr_text.encode("utf-8"),
                stdout_truncated=False,
                stderr_truncated=False,
            )
        )
        service = UbusService(mock_rt)
        res = service.ubus_handle_process_poll(MagicMock(), {"pid": pid})
        assert res["status"] == "ok"
        assert res["exit_code"] == exit_code
        assert res["finished"] is finished
        assert res["stdout"] == stdout_text
        assert res["stderr"] == stderr_text
    finally:
        state.cleanup()


@given(
    pid=st.integers(1, 65535),
    stdout_tail=st.binary(max_size=32),
    stderr_tail=st.binary(max_size=32),
)
def test_ubus_handle_process_poll_binary_hex_fallback(
    pid: int,
    stdout_tail: bytes,
    stderr_tail: bytes,
) -> None:
    stdout_data = b"\xff" + stdout_tail
    stderr_data = b"\x80" + stderr_tail
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.process_poll = AsyncMock(
            return_value=pb.ProcessPollResponse(
                status=1,
                exit_code=1,
                finished=True,
                stdout_data=stdout_data,
                stderr_data=stderr_data,
                stdout_truncated=False,
                stderr_truncated=False,
            )
        )
        service = UbusService(mock_rt)
        res = service.ubus_handle_process_poll(MagicMock(), {"pid": pid})
        assert res["status"] == "error"
        assert res["stdout"] == f"<hex:{stdout_data.hex()}>"
        assert res["stderr"] == f"<hex:{stderr_data.hex()}>"
    finally:
        state.cleanup()


@given(
    topic=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
    flag=st.booleans(),
)
def test_ubus_notify_lifecycle(topic: str, flag: bool) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus: Any = MagicMock()
        mock_ubus.connect.return_value = True

        with patch.object(ubus_mod, "ubus", mock_ubus):
            service = UbusService(mock_rt)

            # Inactive service returns False
            assert service.notify(topic, {"synchronized": flag}) is False

            # Active service sends event
            service.start()
            assert service.notify(topic, {"synchronized": flag}) is True
            assert mock_ubus.send.called
            assert mock_ubus.send.call_args[0][0] == f"mcubridge.{topic}"

            # Error handling
            mock_ubus.send.side_effect = OSError("Send error")
            assert service.notify(topic, {"synchronized": flag}) is False
            service.stop()
    finally:
        state.cleanup()


@given(
    topic=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
    flag=st.booleans(),
)
def test_ubus_notify_with_boolean_connection(topic: str, flag: bool) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus: Any = MagicMock()
        mock_ubus.connect.return_value = True

        with patch.object(ubus_mod, "ubus", mock_ubus):
            service = UbusService(mock_rt)

            service.start()
            assert service.notify(topic, {"synchronized": flag}) is True
            assert mock_ubus.send.called
            assert mock_ubus.send.call_args[0][0] == f"mcubridge.{topic}"
            assert mock_ubus.send.call_args[0][1] == {"synchronized": flag}

            service.stop()
            assert mock_ubus.disconnect.called
    finally:
        state.cleanup()


@given(
    key=st.text(min_size=1, max_size=32).filter(lambda k: "\x00" not in k),
    raw=st.one_of(st.none(), st.binary(max_size=64)),
)
def test_ubus_handle_datastore_get_property(key: str, raw: bytes | None) -> None:
    from mcubridge.services.ubus import format_ubus_bytes

    cfg = RuntimeConfig()
    state = create_runtime_state(cfg)
    try:
        mock_cache = AsyncMock()
        mock_cache.get.return_value = raw
        state.datastore_cache = mock_cache
        service = UbusService(MockRuntimeFacade(cfg, state))
        res = service.ubus_handle_datastore_get(MagicMock(), {"key": key})
        if raw is None:
            assert res == {"status": "not_found", "key": key}
        else:
            assert res == {"status": "ok", "key": key, "value": format_ubus_bytes(raw)}
        mock_cache.get.assert_awaited_with(key)
    finally:
        state.cleanup()


@given(raw=st.one_of(st.none(), st.binary(max_size=64)))
def test_ubus_handle_mailbox_read_property(raw: bytes | None) -> None:
    from mcubridge.services.ubus import format_ubus_bytes

    cfg = RuntimeConfig()
    state = create_runtime_state(cfg)
    try:
        mock_queue = AsyncMock()
        if raw is None:
            mock_queue.popleft.side_effect = IndexError("popleft from empty deque")
        else:
            mock_queue.popleft.return_value = raw
        state.mailbox_incoming_queue = mock_queue
        service = UbusService(MockRuntimeFacade(cfg, state))
        res = service.ubus_handle_mailbox_read(MagicMock(), {})
        if raw is None:
            assert res == {"status": "empty"}
        else:
            assert res == {"status": "ok", "message": format_ubus_bytes(raw)}
    finally:
        state.cleanup()


@given(key=st.text(min_size=1, max_size=32).filter(lambda k: "\x00" not in k))
def test_ubus_handle_datastore_get_cache_none(key: str) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.state.datastore_cache = None
        service = UbusService(mock_rt)
        res = service.ubus_handle_datastore_get(MagicMock(), {"key": key})
        assert res == {"status": "error", "message": "Datastore cache unavailable"}
    finally:
        state.cleanup()


async def _verify_ubus_run_sync_with_running_loop(result_val: str) -> bool:
    with _mock_runtime_ctx() as mock_rt:
        service = UbusService(mock_rt)

        async def sample_async() -> str:
            await asyncio.sleep(0.001)
            return result_val

        res = await asyncio.to_thread(service.run_sync, sample_async())
        assert res == result_val
    return True


@given(result_val=st.text(min_size=1, max_size=24))
def test_ubus_run_sync_with_running_loop(result_val: str) -> None:
    assert asyncio.run(_verify_ubus_run_sync_with_running_loop(result_val))


@given(payload=st.binary(max_size=64))
def test_ubus_handle_file_write_property(payload: bytes) -> None:
    """Binary hex and UTF-8 payloads round-trip cleanly; invalid encodings are rejected."""
    cfg = RuntimeConfig()
    state = create_runtime_state(cfg)
    try:
        mock_rt = MockRuntimeFacade(cfg, state)
        service = UbusService(mock_rt)
        res_hex = service.ubus_handle_file_write(
            MagicMock(), {"path": "bin.dat", "data": payload.hex(), "encoding": "hex"}
        )
        assert res_hex == {"status": "accepted", "path": "bin.dat", "bytes_requested": len(payload)}
        mock_rt.file_write.assert_awaited_once_with("bin.dat", payload)

        text: str | None = None
        decode_error: UnicodeDecodeError | None = None
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            decode_error = exc

        if decode_error is not None:
            assert decode_error.encoding == "utf-8"
        elif text is not None:
            mock_rt.file_write.reset_mock()
            res_utf8 = service.ubus_handle_file_write(MagicMock(), {"path": "test.txt", "data": text})
            assert res_utf8 == {"status": "accepted", "path": "test.txt", "bytes_requested": len(payload)}
            mock_rt.file_write.assert_awaited_once_with("test.txt", payload)

        mock_rt.file_write.reset_mock()
        bad_hex = service.ubus_handle_file_write(MagicMock(), {"path": "x", "data": "zz", "encoding": "hex"})
        bad_enc = service.ubus_handle_file_write(MagicMock(), {"path": "x", "data": "a", "encoding": "base64"})
        assert bad_hex["status"] == "error"
        assert bad_enc["status"] == "error"
        mock_rt.file_write.assert_not_awaited()
    finally:
        state.cleanup()


@given(ok=st.booleans())
def test_ubus_handle_link_reset(ok: bool) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_rt.reset_link = AsyncMock(return_value=ok)
        service = UbusService(mock_rt)
        res = service.ubus_handle_link_reset(MagicMock(), {})
        assert res == {"status": "ok" if ok else "error"}
        mock_rt.reset_link.assert_awaited_once()
    finally:
        state.cleanup()


@given(synchronized=st.booleans())
def test_ubus_handle_ping(synchronized: bool) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        if not synchronized:
            mock_rt.state.connection_fsm.disconnect()
        service = UbusService(mock_rt)
        res = service.ubus_handle_ping(MagicMock(), {})
        assert res["status"] == ("ok" if synchronized else "not_synchronized")
        assert res["connected"] is synchronized
        assert res["synchronized"] is synchronized
    finally:
        state.cleanup()


async def test_ubus_service_run_loop(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    mock_ubus: Any = MagicMock()
    mock_ubus.loop = MagicMock()
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    # When not active, run returns immediately
    await service.run()
    mock_ubus.loop.assert_not_called()

    service.connection = True
    service.is_active = True

    async def cancel_soon() -> None:
        await asyncio.sleep(0.02)
        service.is_active = False

    async with asyncio.TaskGroup() as tg:
        tg.create_task(service.run())
        tg.create_task(cancel_soon())

    assert mock_ubus.loop.call_count > 0


@given(synchronized=st.booleans(), err_msg=st.text(min_size=1, max_size=32))
def test_ubus_service_rpc_callback_execution(synchronized: bool, err_msg: str) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_req = MagicMock()

    with ExitStack() as stack:
        mock_rt = stack.enter_context(_mock_runtime_ctx())
        if not synchronized:
            mock_rt.state.connection_fsm.disconnect()
        stack.enter_context(patch.object(ubus_mod, "ubus", mock_ubus))

        service = UbusService(mock_rt)
        assert service.start() is True
        methods = mock_ubus.add.call_args[0][1]
        assert "ping" in methods
        cb = methods["ping"]["method"]

        cb(mock_req, {})
        mock_req.reply.assert_called_once_with(
            {
                "status": "ok" if synchronized else "not_synchronized",
                "connected": synchronized,
                "synchronized": synchronized,
            }
        )
        cb(None, {})
        service.stop()

        failing_service = UbusService(mock_rt)
        stack.enter_context(patch.object(failing_service, "ubus_handle_ping", side_effect=ValueError(err_msg)))
        assert failing_service.start() is True
        fail_cb = mock_ubus.add.call_args[0][1]["ping"]["method"]
        with pytest.raises(ValueError, match=re.escape(err_msg)):
            fail_cb(mock_req, {})
        failing_service.stop()


def test_ubus_service_connect_returns_none(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    import mcubridge.services.ubus as ubus_mod

    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = None
    mocker.patch.object(ubus_mod, "ubus", mock_ubus)

    service = UbusService(mock_runtime)
    assert service.start(max_attempts=1) is False
    assert not service.is_active


@given(topic=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16))
def test_ubus_service_notify_branches(topic: str) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_backend: Any = MagicMock()
        service = UbusService(mock_rt, ubus_module=mock_backend)
        # When inactive
        assert service.notify(topic, {"a": 1}) is False

        service.connection = True
        service.is_active = True

        # Successful notification
        mock_backend.send.return_value = True
        assert service.notify(topic, {"status": "ok"}) is True
        mock_backend.send.assert_called_once_with(f"mcubridge.{topic}", {"status": "ok"})

        # Error during send
        mock_backend.send.side_effect = OSError("ubusd buffer full")
        assert service.notify(topic, {"status": "ok"}) is False

        # The module-level send result is the notification result.
        mock_backend.send.side_effect = None
        mock_backend.send.return_value = False
        assert service.notify(topic, {"status": "ok"}) is False

        service_no_send = UbusService(mock_rt, ubus_module=MagicMock(spec=[]))
        service_no_send.connection = True
        service_no_send.is_active = True
        assert service_no_send.notify(topic, {"status": "ok"}) is False

        inactive_service = UbusService(mock_rt, ubus_module=mock_backend)
        inactive_service.connection = True
        assert inactive_service.notify(topic, {"status": "ok"}) is False

        no_backend_service = UbusService(mock_rt, ubus_module=None)
        no_backend_service.ubus_backend = None
        no_backend_service.connection = True
        no_backend_service.is_active = True
        assert no_backend_service.notify(topic, {"status": "ok"}) is False
    finally:
        state.cleanup()


def test_ubus_service_register_methods_requires_module_api(mock_runtime: MockRuntimeFacade) -> None:
    mock_ubus: Any = MagicMock(spec=[])
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    service.connection = True
    with pytest.raises(RuntimeError, match="callable add"):
        service.register_methods()


def test_ubus_service_stop_disconnects_module_api(mock_runtime: MockRuntimeFacade) -> None:
    mock_backend: Any = MagicMock()
    service = UbusService(mock_runtime, ubus_module=mock_backend)
    service.connection = True
    service.is_active = True
    event_loop = asyncio.new_event_loop()
    service.loop = event_loop

    service.stop()

    assert not service.is_active
    assert vars(service)["connection"] is None
    assert service.loop is None
    mock_backend.disconnect.assert_called_once_with()
    event_loop.close()


@given(connect_val=st.one_of(st.integers(), st.text(max_size=8), st.none()))
def test_ubus_service_start_rejects_non_boolean_connect(connect_val: int | str | None) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_backend: Any = MagicMock()
        mock_backend.connect.return_value = connect_val
        service = UbusService(mock_rt, ubus_module=mock_backend)

        assert service.start(max_attempts=1) is False
        assert service.connection is None
        assert not service.is_active
    finally:
        state.cleanup()


@given(err_msg=st.text(min_size=1, max_size=32))
def test_ubus_service_start_disconnects_after_registration_failure(err_msg: str) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_backend: Any = MagicMock()
        mock_backend.connect.return_value = True
        mock_backend.add.side_effect = OSError(err_msg)
        service = UbusService(mock_rt, ubus_module=mock_backend)

        assert service.start(max_attempts=1) is False
        mock_backend.disconnect.assert_called_once_with()
        assert service.connection is None
        assert not service.is_active
    finally:
        state.cleanup()


@given(offset_us=st.integers(-1_000_000, 1_000_000), synced=st.booleans())
def test_ubus_handle_clock_status_and_sync(offset_us: int, synced: bool) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)

        # 1. With clock service available
        mock_clock = MagicMock()
        mock_clock.get_status.return_value = {"status": "ok", "offset_us": offset_us}
        mock_clock.sync_now = AsyncMock(return_value={"status": "ok", "synced": synced})
        mock_rt.clock_sync = mock_clock

        res_status = service.ubus_handle_clock_status(MagicMock(), {})
        assert res_status == {"status": "ok", "offset_us": offset_us}

        res_sync = service.ubus_handle_clock_sync(MagicMock(), {})
        assert res_sync == {"status": "ok", "synced": synced}

        # 2. Without clock service
        mock_rt.clock_sync = None
        err_status = service.ubus_handle_clock_status(MagicMock(), {})
        assert err_status["status"] == "error"
        err_sync = service.ubus_handle_clock_sync(MagicMock(), {})
        assert err_sync["status"] == "error"
    finally:
        state.cleanup()


@given(
    pin=st.integers(0, 63),
    mode=st.sampled_from(["INPUT", "INPUT_PULLUP", "OUTPUT"]),
    interval_ms=st.integers(10, 5000),
)
def test_ubus_handle_pin_subscribe(pin: int, mode: str, interval_ms: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)

        # 1. With GPIO service available
        mock_gpio = MagicMock()
        mock_gpio.subscribe_pin = AsyncMock(return_value={"status": "ok", "pin": pin})
        mock_rt.gpio = mock_gpio

        res = service.ubus_handle_pin_subscribe(MagicMock(), {"pin": pin, "mode": mode, "interval_ms": interval_ms})
        assert res == {"status": "ok", "pin": pin}
        mock_gpio.subscribe_pin.assert_awaited_once_with(pin, mode, interval_ms, 1, True)

        # 2. Without GPIO service
        mock_rt.gpio = None
        err = service.ubus_handle_pin_subscribe(MagicMock(), {"pin": pin})
        assert err["status"] == "error"
    finally:
        state.cleanup()


async def test_ubus_schedule_async_in_running_loop(mock_runtime: MockRuntimeFacade) -> None:
    service = UbusService(mock_runtime)
    executed: list[bool] = []

    async def _sample_coro() -> None:
        executed.append(True)

    service.schedule_async(_sample_coro())
    await asyncio.sleep(0.01)
    assert executed == [True]


def test_ubus_schedule_async_with_target_loop(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    service = UbusService(mock_runtime)
    mock_loop = MagicMock()
    mock_loop.is_running.return_value = True
    service.loop = mock_loop

    mock_run_ts = MagicMock()
    mocker.patch.object(asyncio, "run_coroutine_threadsafe", mock_run_ts)

    async def _sample_coro() -> None:
        pass

    coro = _sample_coro()
    try:
        service.schedule_async(coro)
        mock_run_ts.assert_called_once_with(coro, mock_loop)
    finally:
        coro.close()


@given(status_val=st.text(min_size=1, max_size=16))
def test_ubus_run_coro_sync_threadsafe(status_val: str) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        service.loop = mock_loop

        mock_fut = MagicMock()
        mock_fut.result.return_value = {"status": status_val}

        async def _sample() -> dict[str, str]:
            return {"status": status_val}

        coro = _sample()
        try:
            with patch.object(asyncio, "run_coroutine_threadsafe", return_value=mock_fut) as mock_run_ts:
                res = service.run_sync(coro)
                assert res == {"status": status_val}
                mock_run_ts.assert_called_once_with(coro, mock_loop)
        finally:
            coro.close()
    finally:
        state.cleanup()


async def _sample_status(status_val: str) -> dict[str, str]:
    return {"status": status_val}


async def _verify_ubus_run_coro_sync_rejects_nested_loop(status_val: str) -> bool:
    with _mock_runtime_ctx() as mock_rt:
        service = UbusService(mock_rt)
        service.loop = None
        with pytest.raises(RuntimeError, match="cannot start a nested event loop"):
            service.run_sync(_sample_status(status_val))
    return True


@given(status_val=st.text(min_size=1, max_size=16))
def test_ubus_run_coro_sync_rejects_nested_loop_without_target(status_val: str) -> None:
    assert asyncio.run(_verify_ubus_run_coro_sync_rejects_nested_loop(status_val))


async def _verify_ubus_run_coro_sync_same_loop(status_val: str) -> bool:
    with _mock_runtime_ctx() as mock_rt:
        service = UbusService(mock_rt, loop=asyncio.get_running_loop())
        with pytest.raises(RuntimeError, match="cannot block the asyncio loop"):
            service.run_sync(_sample_status(status_val))
    return True


@given(status_val=st.text(min_size=1, max_size=16))
def test_ubus_run_coro_sync_same_loop(status_val: str) -> None:
    assert asyncio.run(_verify_ubus_run_coro_sync_same_loop(status_val))


def test_ubus_register_methods_no_add(mock_runtime: MockRuntimeFacade) -> None:
    service = UbusService(mock_runtime, ubus_module=object())
    service.connection = True
    with pytest.raises(RuntimeError, match="callable add"):
        service.register_methods()


@given(raw=st.binary())
def test_format_ubus_bytes_property(raw: bytes) -> None:
    from mcubridge.services.ubus import format_ubus_bytes

    formatted = format_ubus_bytes(raw)
    assert isinstance(formatted, str)
    try:
        decoded = raw.decode("utf-8")
        assert formatted == decoded
    except UnicodeDecodeError:
        assert formatted == f"<hex:{raw.hex()}>"


@given(pin=st.integers(0, 255), val=st.integers(0, 1023))
def test_ubus_handle_pin_write_property(pin: int, val: int) -> None:
    cfg = RuntimeConfig()
    state = create_runtime_state(cfg)
    mock_rt = MockRuntimeFacade(cfg, state)
    svc = UbusService(mock_rt)
    try:
        # Digital write
        resp_d = svc.ubus_handle_digital_write(None, {"pin": pin, "value": val})
        assert resp_d == {"status": "accepted", "pin": pin, "value": val}
        assert mock_rt.serial is not None
        mock_rt.serial.invoke_rpc.assert_awaited_once_with(
            mock_rt.serial.rpcs.rpc.pb.GpioService.DigitalWrite,
            pb.DigitalWrite(pin=pin, value=val),
        )

        # Analog write
        resp_a = svc.ubus_handle_analog_write(None, {"pin": pin, "value": val})
        assert resp_a == {"status": "accepted", "pin": pin, "value": val}
        assert mock_rt.serial is not None
        mock_rt.serial.invoke_rpc.assert_awaited_with(
            mock_rt.serial.rpcs.rpc.pb.GpioService.AnalogWrite,
            pb.AnalogWrite(pin=pin, value=val),
        )
    finally:
        state.cleanup()


@given(
    key=st.text(min_size=1, max_size=64).filter(lambda k: "\x00" not in k),
    val=st.text(max_size=128).filter(lambda v: "\x00" not in v),
    msg_text=st.text(max_size=128),
)
def test_ubus_handle_datastore_and_mailbox_property(key: str, val: str, msg_text: str) -> None:
    cfg = RuntimeConfig()
    state = create_runtime_state(cfg)
    mock_rt = MockRuntimeFacade(cfg, state)
    svc = UbusService(mock_rt)
    try:
        # Datastore set returns success only after its persistent write finishes.
        mock_rt.datastore_put.return_value = MagicMock(status="ok")
        resp_ds = svc.ubus_handle_datastore_set(None, {"key": key, "value": val})
        assert resp_ds == {"status": "ok", "key": key}
        mock_rt.datastore_put.assert_awaited_once_with(key, val.encode("utf-8"))

        # Mailbox push is accepted only after forwarding or persistent queueing completes.
        resp_mb = svc.ubus_handle_mailbox_push(None, {"message": msg_text})
        assert resp_mb == {"status": "accepted", "message_length": len(msg_text.encode("utf-8"))}
        mock_rt.mailbox_push.assert_awaited_once_with(msg_text.encode("utf-8"))
    finally:
        state.cleanup()


async def test_ubus_service_run_rejects_non_callable_loop(mock_runtime: MockRuntimeFacade) -> None:
    """Reject a connected backend that does not expose an invokable event loop."""
    mock_ubus: Any = MagicMock(spec=[])
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    service.connection = True

    with pytest.raises(RuntimeError, match=r"no callable loop\(\) API"):
        await service.run()


def test_ubus_detect_fd_proc_missing(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    service = UbusService(mock_runtime)
    mocker.patch.object(Path, "exists", return_value=False)
    assert service.detect_ubus_fd() is None


@given(fd_num=st.integers(3, 1024))
def test_ubus_detect_fd_success_and_failures(fd_num: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)

        entry_non_int = MagicMock()
        entry_non_int.name = "non_int"

        entry_pipe = MagicMock()
        entry_pipe.name = str(fd_num + 1)
        entry_pipe.readlink.return_value = "pipe:[123]"

        entry_oserr = MagicMock()
        entry_oserr.name = str(fd_num + 2)
        entry_oserr.readlink.side_effect = OSError("Access denied")

        entry_socket = MagicMock()
        entry_socket.name = str(fd_num)
        entry_socket.readlink.return_value = "socket:[456]"

        mock_socket_instance = MagicMock()
        mock_socket_instance.getpeername.return_value = "/var/run/ubus/ubus.sock"

        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "iterdir", return_value=[entry_non_int, entry_pipe, entry_oserr, entry_socket]),
            patch("socket.socket", return_value=mock_socket_instance),
        ):
            assert service.detect_ubus_fd() == fd_num
            mock_socket_instance.detach.assert_called_once()
    finally:
        state.cleanup()


@given(fd_num=st.integers(3, 1024))
def test_ubus_pump_events_with_detected_socket_fd(fd_num: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus = MagicMock()
        service = UbusService(mock_rt, ubus_module=mock_ubus)
        service.is_active = True

        calls = 0

        def mock_select(
            _rlist: list[int], _w: list[int], _x: list[int], _to: float
        ) -> tuple[list[int], list[int], list[int]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ([fd_num], [], [])
            service.is_active = False
            return ([], [], [])

        with (
            patch.object(service, "detect_ubus_fd", return_value=fd_num),
            patch("select.select", side_effect=mock_select),
        ):
            service.pump_events(mock_ubus.loop)
            mock_ubus.loop.assert_called_once_with(0)
    finally:
        state.cleanup()


def test_ubus_pump_events_fallback_when_fd_not_found(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    mock_ubus = MagicMock()
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    service.is_active = True

    mocker.patch.object(service, "detect_ubus_fd", return_value=None)

    def mock_loop(timeout: int) -> None:
        service.is_active = False

    mock_ubus.loop.side_effect = mock_loop

    service.pump_events(mock_ubus.loop)
    mock_ubus.loop.assert_called_once_with(250)


def test_ubus_connect_preload_uloop_init_handles_error(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    mock_ubus = MagicMock()
    mock_ubus.connect.return_value = True
    service = UbusService(mock_runtime, ubus_module=mock_ubus)

    mocker.patch("ctypes.util.find_library", return_value="libubox.so")
    mocker.patch("ctypes.CDLL", side_effect=OSError("Failed to load libubox"))

    assert service.start(max_attempts=1) is True


@given(fd_num=st.integers(3, 1024))
def test_ubus_detect_fd_socket_peer_oserror_and_iterdir_oserror(fd_num: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        service = UbusService(mock_rt)

        entry_sock = MagicMock()
        entry_sock.name = str(fd_num)
        entry_sock.readlink.return_value = "socket:[999]"

        mock_s = MagicMock()
        mock_s.getpeername.side_effect = OSError("Socket not connected")

        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "iterdir", return_value=[entry_sock]),
            patch("socket.socket", return_value=mock_s),
        ):
            assert service.detect_ubus_fd() is None
            mock_s.detach.assert_called_once()

        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "iterdir", side_effect=OSError("Access denied to proc fd")),
        ):
            assert service.detect_ubus_fd() is None
    finally:
        state.cleanup()


@given(fd_num=st.integers(3, 1024))
def test_ubus_pump_events_select_error_and_loop_error(fd_num: int) -> None:
    mock_rt, state = _create_mock_runtime()
    try:
        mock_ubus = MagicMock()
        service = UbusService(mock_rt, ubus_module=mock_ubus)
        service.is_active = True

        with (
            patch.object(service, "detect_ubus_fd", return_value=fd_num),
            patch("select.select", side_effect=ValueError("Bad file descriptor")),
        ):
            service.pump_events(mock_ubus.loop)
            mock_ubus.loop.assert_not_called()

        # Test loop_ubus(0) error handling
        service.is_active = True
        calls = 0

        def mock_select(
            _r: list[int], _w: list[int], _x: list[int], _to: float
        ) -> tuple[list[int], list[int], list[int]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ([fd_num], [], [])
            service.is_active = False
            return ([], [], [])

        mock_ubus.loop.side_effect = RuntimeError("Dispatch error")
        with (
            patch.object(service, "detect_ubus_fd", return_value=fd_num),
            patch("select.select", side_effect=mock_select),
        ):
            service.pump_events(mock_ubus.loop)
            mock_ubus.loop.assert_called_once_with(0)
    finally:
        state.cleanup()


def test_ubus_pump_events_fallback_loop_error(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    mock_ubus = MagicMock()
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    service.is_active = True

    mocker.patch.object(service, "detect_ubus_fd", return_value=None)

    def mock_loop(_to: int) -> None:
        service.is_active = False
        raise RuntimeError("Native poll error")

    mock_ubus.loop.side_effect = mock_loop

    service.pump_events(mock_ubus.loop)
    mock_ubus.loop.assert_called_once_with(250)


async def test_ubus_service_run_cancelled_stops_service(mock_runtime: MockRuntimeFacade, mocker: MockerFixture) -> None:
    import time

    mock_ubus = MagicMock()
    service = UbusService(mock_runtime, ubus_module=mock_ubus)
    service.connection = True
    service.is_active = True

    def slow_pump(_loop: Any) -> None:
        while service.is_active:
            time.sleep(0.01)

    mocker.patch.object(service, "pump_events", side_effect=slow_pump)

    task = asyncio.create_task(service.run())
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert not service.is_active


def test_ubus_mailbox_push_does_not_acknowledge_persistence_failure(
    mock_runtime: MockRuntimeFacade,
) -> None:
    service = UbusService(mock_runtime)
    mock_runtime.mailbox_push.side_effect = LmdbStorageError("disk full")

    with pytest.raises(LmdbStorageError, match="disk full"):
        service.ubus_handle_mailbox_push(None, {"message": "must-persist"})
    mock_runtime.mailbox_push.assert_awaited_once_with(b"must-persist")


def test_ubus_datastore_get_storage_failure_is_not_not_found(
    mock_runtime: MockRuntimeFacade,
) -> None:
    service = UbusService(mock_runtime)
    mock_runtime.state.datastore_cache = AsyncMock()
    mock_runtime.state.datastore_cache.get.side_effect = LmdbStorageError("disk unavailable")

    result = service.ubus_handle_datastore_get(None, {"key": "key"})

    assert result == {"status": "error", "message": "Datastore read failed", "key": "key"}


def test_ubus_mailbox_read_storage_failure_is_not_reported_as_empty(
    mock_runtime: MockRuntimeFacade,
) -> None:
    from mcubridge.state.storage import LmdbStorageError

    service = UbusService(mock_runtime)
    queue = AsyncMock()
    queue.popleft.side_effect = LmdbStorageError("mailbox storage unavailable")
    mock_runtime.state.mailbox_incoming_queue = queue

    result = service.ubus_handle_mailbox_read(None, {})

    assert result == {"status": "error", "message": "Mailbox read failed"}
    queue.popleft.assert_awaited_once_with()


async def test_ubus_status_and_clock_marshal_off_thread_calls() -> None:
    with _mock_runtime_ctx() as mock_rt:
        loop = asyncio.get_running_loop()
        loop_tid = threading.get_ident()
        observed_threads: list[int] = []

        mock_clock = MagicMock()

        def _clock_status() -> dict[str, Any]:
            observed_threads.append(threading.get_ident())
            return {"status": "ok", "is_synchronized": True, "offset_us": 250}

        mock_clock.get_status.side_effect = _clock_status
        mock_rt.clock_sync = mock_clock

        service = UbusService(mock_rt, loop=loop)

        # Calling on the event loop thread itself executes directly without deadlocking
        same_thread_res = service.ubus_handle_clock_status(None, {})
        assert same_thread_res["offset_us"] == 250

        # Calling from a worker thread marshals onto the asyncio loop thread
        off_thread_clock = await asyncio.to_thread(service.ubus_handle_clock_status, None, {})
        off_thread_status = await asyncio.to_thread(service.ubus_handle_status, None, {})
        assert off_thread_clock["offset_us"] == 250
        assert off_thread_status["connected"] is True
        assert observed_threads == [loop_tid, loop_tid]


def test_ubus_pin_subscribe_normalizes_enum_and_default_modes(mock_runtime: MockRuntimeFacade) -> None:
    service = UbusService(mock_runtime)
    mock_gpio = MagicMock()
    mock_gpio.subscribe_pin = AsyncMock(return_value={"status": "ok"})
    mock_runtime.gpio = mock_gpio

    res_prefixed = service.ubus_handle_pin_subscribe(None, {"pin": 4, "mode": "pin_output", "interval_ms": 50})
    assert res_prefixed["status"] == "ok"
    mock_gpio.subscribe_pin.assert_awaited_with(4, "OUTPUT", 50, 1, True)

    res_enum_int = service.ubus_handle_pin_subscribe(None, {"pin": 5, "mode": 2, "interval_ms": 50})
    assert res_enum_int["status"] == "ok"
    mock_gpio.subscribe_pin.assert_awaited_with(5, "INPUT_PULLUP", 50, 1, True)

    res_default = service.ubus_handle_pin_subscribe(None, {"pin": 6})
    assert res_default["status"] == "ok"
    mock_gpio.subscribe_pin.assert_awaited_with(6, "INPUT", 500, 1, True)


def test_ubus_connection_always_disconnects_on_exit_and_error() -> None:
    from mcubridge.transport.ubus_client import ubus_connection

    mock_ubus = MagicMock()
    mock_ubus.connect.return_value = True

    with ubus_connection(mock_ubus) as conn:
        assert conn is mock_ubus
    mock_ubus.disconnect.assert_called_once_with()

    mock_ubus.disconnect.reset_mock()
    with pytest.raises(RuntimeError, match="boom"):
        with ubus_connection(mock_ubus):
            raise RuntimeError("boom")
    mock_ubus.disconnect.assert_called_once_with()

    # Backend without disconnect() still exits cleanly
    mock_minimal = MagicMock(spec=["connect"])
    mock_minimal.connect.return_value = True
    with ubus_connection(mock_minimal) as conn2:
        assert conn2 is mock_minimal
